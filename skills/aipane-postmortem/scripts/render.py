"""Deterministic 4-band dual-track SVG -> 2x PNG renderer, Markdown report
generator, and grounded AI-poster prompt exporter for ``aipane-postmortem``.

Pure Python 3.9+ stdlib only (imports sibling ``schema`` module exclusively;
zero repo-root ``lib/`` imports, zero third-party packages).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
from typing import Any
import xml.etree.ElementTree as ET
import zlib

try:
    import schema
except ImportError:  # pragma: no cover - fallback when imported as package
    from . import schema  # type: ignore[no-redef]


class MissingRasterizerError(schema.PostmortemError):
    """Raised when ``require_png=True`` and no working SVG->PNG rasterizer is available."""


VALID_THEMES = ("light", "dark")
VALID_RASTERIZERS = ("auto", "rsvg", "resvg", "chrome", "inkscape", "none")

FONT_SANS = (
    '"PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", '
    '"Source Han Sans SC", "Microsoft YaHei", -apple-system, '
    'BlinkMacSystemFont, sans-serif'
)
FONT_MONO = (
    '"SF Mono", "JetBrains Mono", "Menlo", "Cascadia Mono", '
    '"DejaVu Sans Mono", ui-monospace, monospace'
)

# Concrete hex palettes ONLY — zero CSS var(--...) so rsvg-convert renders accurately.
PALETTES: dict[str, dict[str, Any]] = {
    "light": {
        "canvas_bg": "#FAF6EF",
        "dot_color": "#D7CEC0",
        "dot_opacity": "0.42",
        "card_bg": "#FFFFFF",
        "card_bg_alt": "#F7F2E9",
        "card_border": "#E3DACB",
        "divider": "#E6DEC9",
        "grid_line": "#EAE2D4",
        "ink_primary": "#26233A",
        "ink_secondary": "#575279",
        "ink_muted": "#797593",
        "ink_on_solid": "#FFFFFF",
        "pill_bg": "#F4EEE4",
        "pill_border": "#DFD6C7",
        "mono_pill_bg": "#F1ECE2",
        "mono_pill_border": "#DCD3C4",
        "mono_pill_ink": "#3B3654",
        "rework_accent": "#C87D20",
        "rework_bg": "#FDF2E1",
        "rework_border": "#E4B56C",
        "lane_alt_bg": "#F8F3EB",
        "group_sep_bg": "#F3EDE3",
        "axis_break_bg": "#F7EBDA",
        "axis_break_stroke": "#C87D20",
        "hatch_wait_stroke": "#797593",
        "categories": {
            "prep": {
                "solid": "#6E6A86",
                "cap": "#4B4761",
                "soft": "#E0DFE9",
                "soft_border": "#B4B1C6",
                "band_tint": "#F3F1EC",
                "text_on_soft": "#26233A",
            },
            "think": {
                "solid": "#5B5EA6",
                "cap": "#3D3F7A",
                "soft": "#DCDDF2",
                "soft_border": "#A8AAD6",
                "band_tint": "#F2F1F9",
                "text_on_soft": "#26233A",
            },
            "build": {
                "solid": "#3B7A8C",
                "cap": "#255563",
                "soft": "#D1E6EC",
                "soft_border": "#8FBBC7",
                "band_tint": "#EFF6F8",
                "text_on_soft": "#1B3B45",
            },
            "review": {
                "solid": "#C34043",
                "cap": "#8F2528",
                "soft": "#F4D4D5",
                "soft_border": "#DD989A",
                "band_tint": "#FBF2F2",
                "text_on_soft": "#5C1A1C",
            },
            "ship": {
                "solid": "#4D8066",
                "cap": "#315945",
                "soft": "#D5E8DE",
                "soft_border": "#96BEA9",
                "band_tint": "#F0F7F3",
                "text_on_soft": "#1E4230",
            },
            "wait": {
                "solid": "#988D82",
                "cap": "#6B6158",
                "soft": "#ECE6DE",
                "soft_border": "#C9BFB3",
                "band_tint": "#F5F1EC",
                "text_on_soft": "#4A423A",
            },
        },
        "badges": {
            "adopt": {"fg": "#945608", "bg": "#FEF3C7", "border": "#E3B34C"},
            "bug": {"fg": "#1E6040", "bg": "#D9F2E4", "border": "#84C4A4"},
            "flaw": {"fg": "#A8282B", "bg": "#FDE2E2", "border": "#E39597"},
            "speed": {"fg": "#575279", "bg": "#EFEBE4", "border": "#CCC4B8"},
            "straggler": {"fg": "#945608", "bg": "#FDEBD0", "border": "#DF9E46"},
        },
        "kpi_accents": {
            "neutral": "#6E6A86",
            "teal": "#3B7A8C",
            "indigo": "#5B5EA6",
            "crimson": "#C34043",
            "sage": "#4D8066",
            "amber": "#C87D20",
        },
    },
    "dark": {
        "canvas_bg": "#181A20",
        "dot_color": "#2E3342",
        "dot_opacity": "0.55",
        "card_bg": "#22252E",
        "card_bg_alt": "#1D2028",
        "card_border": "#343947",
        "divider": "#323746",
        "grid_line": "#2B303E",
        "ink_primary": "#E6E3DC",
        "ink_secondary": "#B4B8C5",
        "ink_muted": "#858B9C",
        "ink_on_solid": "#14161D",
        "pill_bg": "#2A2E3A",
        "pill_border": "#3C4253",
        "mono_pill_bg": "#292D38",
        "mono_pill_border": "#3B4152",
        "mono_pill_ink": "#D8DBE6",
        "rework_accent": "#E6A145",
        "rework_bg": "#3A2C16",
        "rework_border": "#8A6228",
        "lane_alt_bg": "#1F222B",
        "group_sep_bg": "#262A35",
        "axis_break_bg": "#31281B",
        "axis_break_stroke": "#E6A145",
        "hatch_wait_stroke": "#858B9C",
        "categories": {
            "prep": {
                "solid": "#9894B8",
                "cap": "#CCC9E6",
                "soft": "#313044",
                "soft_border": "#585475",
                "band_tint": "#1F202B",
                "text_on_soft": "#E6E3DC",
            },
            "think": {
                "solid": "#8488D6",
                "cap": "#B8BBF5",
                "soft": "#2B2D4B",
                "soft_border": "#525694",
                "band_tint": "#1E1F30",
                "text_on_soft": "#E6E3DC",
            },
            "build": {
                "solid": "#58A6BD",
                "cap": "#99D5E6",
                "soft": "#1F363F",
                "soft_border": "#3D6C7C",
                "band_tint": "#1B2429",
                "text_on_soft": "#E6E3DC",
            },
            "review": {
                "solid": "#E06F73",
                "cap": "#F7ADB0",
                "soft": "#422427",
                "soft_border": "#8A4549",
                "band_tint": "#271D1F",
                "text_on_soft": "#E6E3DC",
            },
            "ship": {
                "solid": "#69AD8B",
                "cap": "#A3DABF",
                "soft": "#20372C",
                "soft_border": "#3F715A",
                "band_tint": "#1B2521",
                "text_on_soft": "#E6E3DC",
            },
            "wait": {
                "solid": "#A0988E",
                "cap": "#CFC8C0",
                "soft": "#2F2D2B",
                "soft_border": "#59544F",
                "band_tint": "#201F1F",
                "text_on_soft": "#E6E3DC",
            },
        },
        "badges": {
            "adopt": {"fg": "#F6C56B", "bg": "#3B2E16", "border": "#7A5D25"},
            "bug": {"fg": "#7CE0AE", "bg": "#183628", "border": "#2F6E50"},
            "flaw": {"fg": "#F5898C", "bg": "#401E21", "border": "#853B41"},
            "speed": {"fg": "#B4B8C5", "bg": "#2B2F3B", "border": "#484E61"},
            "straggler": {"fg": "#F5B869", "bg": "#3D2B14", "border": "#825924"},
        },
        "kpi_accents": {
            "neutral": "#9894B8",
            "teal": "#58A6BD",
            "indigo": "#8488D6",
            "crimson": "#E06F73",
            "sage": "#69AD8B",
            "amber": "#E6A145",
        },
    },
}

CATEGORY_ZH: dict[str, str] = {
    "prep": "准备/收口",
    "think": "思考/圆桌",
    "build": "开发/实现",
    "review": "独立审查",
    "ship": "验证/发布",
    "wait": "等待/空档",
}

TOPOLOGY_ZH: dict[str, str] = {
    "serial": "串行",
    "fanout": "并行扇出",
    "swarm": "Swarm 协作",
    "review": "独立审查",
    "rework": "定向返工",
}

TOPOLOGY_GLYPH: dict[str, str] = {
    "serial": "●",
    "fanout": "∥",
    "swarm": "⊢",
    "review": "◎",
    "rework": "↺",
}

ROLE_SHORT: dict[str, str] = {
    "coordinator": "Coordinator",
    "roundtable_designer": "Roundtable",
    "researcher": "Researcher",
    "implementer": "Worker",
    "reviewer": "Reviewer",
    "verifier": "Verifier",
    "subagent": "Subagent",
    "other": "Actor",
}

ROLE_TO_CATEGORY: dict[str, str] = {
    "coordinator": "prep",
    "roundtable_designer": "think",
    "researcher": "think",
    "implementer": "build",
    "reviewer": "review",
    "verifier": "ship",
    "subagent": "build",
    "other": "prep",
}

OUTCOME_ZH: dict[str, str] = {
    "completed": "已完成",
    "partial": "部分完成",
    "failed": "失败",
    "aborted": "已中止",
}

BADGE_GLYPH: dict[str, str] = {
    "adopt": "★",
    "bug": "✓",
    "flaw": "!",
    "speed": "⚡",
    "straggler": "▲",
}

CONTRIBUTION_ZH: dict[str, str] = {
    "anchor": "核心支柱 (anchor)",
    "strong_complement": "强力互补 (strong_complement)",
    "solid_baseline": "稳定基线 (solid_baseline)",
    "mixed_risk": "功过参半 (mixed_risk)",
    "low_yield": "低产出 (low_yield)",
}

RIGOR_ZH: dict[str, str] = {
    "L0_armchair": "L0 纸上推演",
    "L1_code_cited": "L1 代码实证",
    "L2_calc_or_static": "L2 静检/推算",
    "L3_runtime_probed": "L3 运行实测",
}

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_CSS_VAR_RE = re.compile(r"\bvar\s*\(\s*--", re.IGNORECASE)
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,160}$")


# ---------------------------------------------------------------------------
# Text measurement, XML 1.0 escaping, truncation, wrapping, timezone display
# ---------------------------------------------------------------------------


def _is_xml10_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        cp in (0x9, 0xA, 0xD)
        or (0x20 <= cp <= 0xD7FF)
        or (0xE000 <= cp <= 0xFFFD)
        or (0x10000 <= cp <= 0x10FFFF)
    )


def xml_escape(value: Any) -> str:
    """Escape text for XML 1.0 attributes/nodes and strip all XML 1.0 illegal chars."""
    raw = "" if value is None else str(value)
    text = "".join(ch for ch in raw if _is_xml10_char(ch))
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _display_dt(dt: datetime | None, raw_ts: Any = None) -> datetime | None:
    """Preserve explicit numeric UTC offsets; convert UTC 'Z' timestamps to local timezone."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt
    raw_str = str(raw_ts).strip() if isinstance(raw_ts, str) else ""
    if raw_str.endswith(("Z", "z")):
        return dt.astimezone()
    return dt


def measure_text_px(text: str, font_size: float, mono: bool = False) -> float:
    """Conservative CJK + ASCII pixel width estimator (pure stdlib).

    Covers wider CJK system fonts (Hiragino Sans GB / Noto Sans CJK SC) so
    labels never clip across macOS, Linux, or Windows rasterizers.
    """
    if not text:
        return 0.0
    if mono:
        return sum(font_size * (1.06 if ord(ch) > 127 else 0.62) for ch in text)
    width = 0.0
    for ch in text:
        if ord(ch) > 127:
            width += font_size * 1.06
        elif ch.isupper() or ch in "WM@#%&":
            width += font_size * 0.68
        elif ch in "il1.,:;!|'\"()[] ":
            width += font_size * 0.34
        else:
            width += font_size * 0.58
    return width


def truncate_text(
    text: str,
    max_px: float,
    font_size: float,
    mono: bool = False,
) -> str:
    """Deterministically truncate ``text`` with an ellipsis to fit ``max_px``."""
    clean = " ".join(str(text).split())
    if not clean or max_px <= 0:
        return ""
    if measure_text_px(clean, font_size, mono=mono) <= max_px:
        return clean
    ell = "…"
    ell_w = measure_text_px(ell, font_size, mono=mono)
    if ell_w > max_px:
        return ""
    acc: list[str] = []
    cur = 0.0
    limit = max_px - ell_w
    for ch in clean:
        cw = measure_text_px(ch, font_size, mono=mono)
        if cur + cw > limit:
            break
        acc.append(ch)
        cur += cw
    if not acc:
        return ell if ell_w <= max_px else ""
    return "".join(acc).rstrip() + ell


def truncate_model_key(key: str, max_px: float, font_size: float) -> str:
    """Deterministic middle-truncation of ``harness:model@effort`` keeping ``@effort``."""
    clean = " ".join(str(key).split())
    if not clean or max_px <= 0:
        return ""
    if measure_text_px(clean, font_size, mono=True) <= max_px:
        return clean

    ell = "…"
    if "@" in clean:
        prefix, effort = clean.rsplit("@", 1)
        suffix = "@" + effort
        suffix_w = measure_text_px(ell + suffix, font_size, mono=True)
        if suffix_w < max_px:
            budget = max_px - suffix_w
            kept: list[str] = []
            used = 0.0
            for ch in prefix:
                cw = measure_text_px(ch, font_size, mono=True)
                if used + cw > budget:
                    break
                kept.append(ch)
                used += cw
            if kept:
                return "".join(kept) + ell + suffix

    if ":" in clean:
        harness, rest = clean.split(":", 1)
        head_base = harness + ":"
        tail = rest[-3:] if len(rest) > 5 else ""
        fixed_w = measure_text_px(head_base + ell + tail, font_size, mono=True)
        if tail and fixed_w <= max_px:
            budget = max_px - fixed_w
            mid: list[str] = []
            used = 0.0
            for ch in rest[:-3]:
                cw = measure_text_px(ch, font_size, mono=True)
                if used + cw > budget:
                    break
                mid.append(ch)
                used += cw
            return head_base + "".join(mid) + ell + tail

    return truncate_text(clean, max_px, font_size, mono=True)


def wrap_text_lines(
    text: str,
    max_px: float,
    font_size: float,
    max_lines: int = 2,
    mono: bool = False,
) -> list[str]:
    """Wrap mixed CJK/ASCII text cleanly into up to ``max_lines`` lines within ``max_px``."""
    clean = " ".join(str(text).split())
    if not clean or max_px <= 0 or max_lines <= 0:
        return []
    if measure_text_px(clean, font_size, mono=mono) <= max_px:
        return [clean]

    tokens: list[str] = []
    buf: list[str] = []
    for ch in clean:
        if ord(ch) > 127:
            if buf:
                tokens.append("".join(buf))
                buf = []
            tokens.append(ch)
        elif ch == " ":
            if buf:
                tokens.append("".join(buf))
                buf = []
            tokens.append(" ")
        else:
            buf.append(ch)
    if buf:
        tokens.append("".join(buf))

    lines: list[str] = []
    cur = ""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if not cur and tok == " ":
            idx += 1
            continue
        candidate = cur + tok
        if measure_text_px(candidate, font_size, mono=mono) <= max_px:
            cur = candidate
            idx += 1
            continue
        if not cur:
            part = ""
            pos = 0
            while pos < len(tok):
                nxt = part + tok[pos]
                if part and measure_text_px(nxt, font_size, mono=mono) > max_px:
                    break
                part = nxt
                pos += 1
            lines.append(part)
            rest = tok[pos:]
            if rest:
                tokens[idx] = rest
            else:
                idx += 1
        else:
            lines.append(cur.rstrip())
            cur = ""
        if len(lines) >= max_lines:
            break

    if cur.strip() and len(lines) < max_lines:
        lines.append(cur.rstrip())
        consumed_all = idx >= len(tokens)
    else:
        consumed_all = idx >= len(tokens) and not cur.strip()

    if not consumed_all and lines:
        remaining = (cur + "".join(tokens[idx:])).strip()
        need_space = (
            bool(lines[-1])
            and bool(remaining)
            and ord(lines[-1][-1]) < 128
            and ord(remaining[0]) < 128
        )
        sep = " " if need_space else ""
        combined = (lines[-1] + sep + remaining).strip()
        lines[-1] = truncate_text(combined, max_px, font_size, mono=mono)
    elif lines:
        lines[-1] = truncate_text(lines[-1], max_px, font_size, mono=mono)

    return lines[:max_lines]


def circled_num(index: int) -> str:
    """Return circled numeral ①..⑳ for 1..20, else ``(N)``."""
    if 1 <= index <= 20:
        return chr(0x2460 + index - 1)
    return f"({index})"


def _format_short_gap(seconds: float) -> str:
    total = int(round(max(0.0, seconds)))
    if total >= 3600:
        h, rem = divmod(total, 3600)
        m = rem // 60
        return f"{h}h{m:02d}m" if m else f"{h}h"
    m = max(1, int(round(total / 60.0)))
    return f"{m}m"


def _normalize_category(raw: Any, fallback: str = "prep") -> str:
    cat = str(raw or "").strip().lower()
    if cat in PALETTES["light"]["categories"]:
        return cat
    if cat in ("verify", "test", "release"):
        return "ship"
    if cat in ("overhead", "setup", "converge"):
        return "prep"
    return fallback


def _extract_review_metrics(
    ev: dict[str, Any] | None,
) -> tuple[int | None, int | None, int | None]:
    """Delegate canonical review counter extraction to ``schema.extract_review_metrics``."""
    rm = schema.extract_review_metrics(ev)
    return rm["findings_total"], rm["factual_hits"], rm["accepted_fixes"]


# ---------------------------------------------------------------------------
# Internal prepared data model & geometry auditor
# ---------------------------------------------------------------------------


@dataclass
class _PhaseItem:
    id: str
    index: int
    label: str
    category: str
    topology: str
    start_s: float
    end_s: float
    duration_s: float
    rework_from_phase: str | None = None
    actor_count: int = 0


@dataclass
class _SpanItem:
    span_id: str
    actor_id: str
    lane_key: str
    phase_id: str | None
    role: str
    category: str
    start_s: float
    end_s: float
    duration_s: float
    is_critical: bool
    is_straggler: bool
    straggler_tail_s: float
    wait_s: float
    wait_intervals: list[tuple[float, float]] = field(default_factory=list)
    badges: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class _LaneItem:
    lane_key: str
    role_label: str
    model_key: str
    group_phase_id: str | None
    group_label: str
    is_coordinator: bool
    is_folded: bool = False
    folded_count: int = 0
    spans: list[_SpanItem] = field(default_factory=list)


@dataclass
class _AxisBreak:
    start_s: float
    end_s: float
    gap_s: float
    label: str
    width_px: float = 78.0


@dataclass
class _CoverageGapGroup:
    code: str
    text: str
    actors: list[str] = field(default_factory=list)


@dataclass
class _PreparedRun:
    run_id: str
    title: str
    task_kind: str
    outcome: str
    started_dt: datetime | None
    ended_dt: datetime | None
    started_display_dt: datetime | None
    ended_display_dt: datetime | None
    wall_s: float
    timeline_end_s: float
    active_compute_s: float | None
    parallel_speedup: float | None
    human_wait_s: float | None
    shape_signature: str
    review_fix_cycles: int
    phases: list[_PhaseItem]
    normal_edges: list[tuple[str, str, str]]
    rework_arcs: list[tuple[str, str, str]]
    phases_overlap: bool
    idle_gap_s: float
    lanes: list[_LaneItem]
    all_lane_count: int
    density_mode: str
    axis_breaks: list[_AxisBreak]
    kpis: list[tuple[str, str, str]]
    all_takeaways: list[tuple[str, str]]
    takeaways: list[tuple[str, str]]
    category_shares: list[tuple[str, float, float]]
    subtitle: str
    coverage_gaps: list[str]
    coverage_gap_groups: list[_CoverageGapGroup]
    actors_count: int


class _TimeMapper:
    """Piecewise linear time -> pixel mapper with automatic long-pause breaks."""

    def __init__(
        self,
        total_s: float,
        plot_x0: float,
        plot_w: float,
        breaks: list[_AxisBreak],
    ) -> None:
        self.total_s = max(total_s, 1.0)
        self.plot_x0 = plot_x0
        self.plot_w = max(plot_w, 100.0)
        self.breaks = sorted(breaks, key=lambda b: b.start_s)
        total_break_px = sum(b.width_px for b in self.breaks)
        if total_break_px > self.plot_w * 0.45 and self.breaks:
            scale = (self.plot_w * 0.45) / total_break_px
            for b in self.breaks:
                b.width_px = max(56.0, b.width_px * scale)
            total_break_px = sum(b.width_px for b in self.breaks)
        total_gap_s = sum(b.gap_s for b in self.breaks)
        self.active_s = max(self.total_s - total_gap_s, 1.0)
        self.linear_px = max(self.plot_w - total_break_px, 40.0)
        self.px_per_sec = self.linear_px / self.active_s

        self.segments: list[tuple[float, float, float, float, _AxisBreak | None]] = []
        cur_t = 0.0
        cur_x = self.plot_x0
        for brk in self.breaks:
            if brk.start_s > cur_t:
                seg_w = (brk.start_s - cur_t) * self.px_per_sec
                self.segments.append((cur_t, brk.start_s, cur_x, cur_x + seg_w, None))
                cur_x += seg_w
            self.segments.append(
                (brk.start_s, brk.end_s, cur_x, cur_x + brk.width_px, brk)
            )
            cur_x += brk.width_px
            cur_t = brk.end_s
        if self.total_s >= cur_t:
            self.segments.append(
                (cur_t, self.total_s, cur_x, self.plot_x0 + self.plot_w, None)
            )

    def to_x(self, t_sec: float) -> float:
        t = min(max(float(t_sec), 0.0), self.total_s)
        for t0, t1, x0, x1, _brk in self.segments:
            if t <= t1 + 1e-6:
                span = t1 - t0
                if span <= 1e-9:
                    return x0
                return x0 + ((t - t0) / span) * (x1 - x0)
        return self.plot_x0 + self.plot_w

    def break_rects(self) -> list[tuple[float, float, _AxisBreak]]:
        return [
            (x0, x1, brk)
            for _t0, _t1, x0, x1, brk in self.segments
            if brk is not None
        ]


class _GeometryAudit:
    """Tracks rendered text bounds and box placements (bars, badges, labels, cards)."""

    def __init__(self, width: int, height: int) -> None:
        self.width = width
        self.height = height
        self.clipped_labels = 0
        self.overlapping_boxes = 0
        self.overflow_warnings = 0
        self._layers: dict[str, list[tuple[float, float, float, float]]] = {}

    def record_text(
        self,
        x: float,
        y_baseline: float,
        text: str,
        font_size: float,
        *,
        mono: bool = False,
        anchor: str = "start",
        box: tuple[float, float, float, float] | None = None,
    ) -> tuple[float, float, float, float]:
        w = measure_text_px(text, font_size, mono=mono)
        if anchor == "middle":
            x0, x1 = x - w / 2.0, x + w / 2.0
        elif anchor == "end":
            x0, x1 = x - w, x
        else:
            x0, x1 = x, x + w
        y0 = y_baseline - font_size * 0.85
        y1 = y_baseline + font_size * 0.25

        tol = 1.8
        clipped = False
        if box is not None:
            bx0, by0, bx1, by1 = box
            if x0 < bx0 - tol or x1 > bx1 + tol or y0 < by0 - tol or y1 > by1 + tol:
                clipped = True
        if x0 < -tol or x1 > self.width + tol or y0 < -tol or y1 > self.height + tol:
            clipped = True
            self.overflow_warnings += 1
        if clipped:
            self.clipped_labels += 1
        return (x0, y0, x1, y1)

    def check_overlap(
        self,
        layer: str,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        pad: float = 0.25,
    ) -> bool:
        for ox0, oy0, ox1, oy1 in self._layers.get(layer, ()):
            if (x1 - pad) > ox0 and (x0 + pad) < ox1 and (y1 - pad) > oy0 and (y0 + pad) < oy1:
                return True
        return False

    def record_box(
        self,
        layer: str,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        *,
        pad: float = 0.25,
    ) -> None:
        if self.check_overlap(layer, x0, y0, x1, y1, pad=pad):
            self.overlapping_boxes += 1
        if x0 < -1.0 or x1 > self.width + 1.0 or y0 < -1.0 or y1 > self.height + 1.0:
            self.overflow_warnings += 1
        self._layers.setdefault(layer, []).append((x0, y0, x1, y1))


# ---------------------------------------------------------------------------
# Run preparation, real topology edges, disjoint wall-share & density scaling
# ---------------------------------------------------------------------------


def _offset_sec(
    ts_str: Any,
    run_start: datetime | None,
    fallback: float,
) -> float:
    dt = schema.parse_iso_ts(ts_str) if isinstance(ts_str, str) else None
    if dt is not None and run_start is not None:
        if (dt.tzinfo is None) == (run_start.tzinfo is None):
            return max(0.0, (dt - run_start).total_seconds())
    return max(0.0, fallback)


def _extract_badges(span: dict[str, Any]) -> list[tuple[str, str]]:
    ev = span.get("eval")
    if not isinstance(ev, dict):
        return []
    raw_badges = ev.get("badges")
    if not isinstance(raw_badges, list):
        return []
    out: list[tuple[str, str]] = []
    valid_kinds = set(schema.BADGE_KINDS)
    for item in raw_badges:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip()
        text = " ".join(str(item.get("text") or "").split())
        if kind in valid_kinds and text:
            out.append((kind, text))
        if len(out) >= 2:
            break
    return out


def _extract_wait_intervals(
    tel: dict[str, Any],
    run_start: datetime | None,
    span_start_s: float,
    span_end_s: float,
) -> list[tuple[float, float]]:
    """Extract ONLY explicitly evidenced wait intervals ``[{started_at, ended_at}]``."""
    raw = tel.get("wait_intervals")
    if not isinstance(raw, list):
        return []
    out: list[tuple[float, float]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        ws_dt = schema.parse_iso_ts(item.get("started_at"))
        we_dt = schema.parse_iso_ts(item.get("ended_at"))
        if ws_dt is None or we_dt is None or run_start is None:
            continue
        if (ws_dt.tzinfo is None) != (run_start.tzinfo is None):
            continue
        if (we_dt.tzinfo is None) != (run_start.tzinfo is None):
            continue
        w0 = max(span_start_s, (ws_dt - run_start).total_seconds())
        w1 = min(span_end_s, (we_dt - run_start).total_seconds())
        if w1 > w0:
            out.append((w0, w1))
    return sorted(out)


def _detect_axis_breaks(
    intervals: list[tuple[float, float]],
    timeline_end_s: float,
) -> list[_AxisBreak]:
    if not intervals or timeline_end_s < 600.0:
        return []
    sorted_iv = sorted(
        (max(0.0, a), max(a, b)) for a, b in intervals if b > a
    )
    if len(sorted_iv) < 2:
        return []

    merged: list[tuple[float, float]] = [sorted_iv[0]]
    for a, b in sorted_iv[1:]:
        prev_a, prev_b = merged[-1]
        if a <= prev_b + 1.0:
            merged[-1] = (prev_a, max(prev_b, b))
        else:
            merged.append((a, b))

    breaks: list[_AxisBreak] = []
    for (_, b_prev), (a_next, _) in zip(merged, merged[1:]):
        gap = a_next - b_prev
        if gap >= 600.0 and gap > 0.35 * timeline_end_s:
            label = f"// 间隔 {_format_short_gap(gap)} //"
            width_px = max(78.0, math.ceil(measure_text_px(label, 9.5, mono=True) + 18.0))
            breaks.append(
                _AxisBreak(
                    start_s=b_prev,
                    end_s=a_next,
                    gap_s=gap,
                    label=label,
                    width_px=width_px,
                )
            )
    return breaks


def _resolve_topology_edges(
    phases: list[_PhaseItem],
    raw_edges: list[Any],
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Build shared ``(normal_edges, rework_arcs)`` from real ``topology.edges[]``.

    Falls back to sequential links ONLY when ``raw_edges`` supplies zero valid edges.
    """
    phase_map = {p.id: p for p in phases}
    normal_edges: list[tuple[str, str, str]] = []
    seen_normal: set[tuple[str, str]] = set()
    rework_arcs: list[tuple[str, str, str]] = []
    seen_rework: set[tuple[str, str]] = set()

    has_explicit_edges = False
    for edge in raw_edges:
        if not isinstance(edge, dict):
            continue
        fp = str(edge.get("from_phase") or "")
        tp = str(edge.get("to_phase") or "")
        if fp not in phase_map or tp not in phase_map or fp == tp:
            continue
        has_explicit_edges = True
        ekind = str(edge.get("kind") or "sequence").strip()
        if ekind == "rework":
            if (fp, tp) not in seen_rework:
                seen_rework.add((fp, tp))
                elabel = str(edge.get("label") or "返工").strip() or "返工"
                rework_arcs.append((fp, tp, elabel))
        else:
            if (fp, tp) not in seen_normal:
                seen_normal.add((fp, tp))
                normal_edges.append((fp, tp, ekind))

    for p in phases:
        if p.rework_from_phase and p.rework_from_phase in phase_map and p.rework_from_phase != p.id:
            pair = (p.rework_from_phase, p.id)
            if pair not in seen_rework:
                seen_rework.add(pair)
                rework_arcs.append((pair[0], pair[1], "审查返工"))

    if not has_explicit_edges and len(phases) >= 2:
        for i in range(len(phases) - 1):
            pair = (phases[i].id, phases[i + 1].id)
            if pair not in seen_normal and pair not in seen_rework:
                seen_normal.add(pair)
                normal_edges.append((pair[0], pair[1], "sequence"))

    return normal_edges, rework_arcs


def _compute_wall_category_shares(
    phases: list[_PhaseItem],
    wall_s: float,
) -> tuple[list[tuple[str, float, float]], bool, float]:
    """Compute disjoint wall-clock category shares across ``[0, wall_s]``.

    Returns ``(shares, phases_overlap, idle_gap_s)``.
    """
    eff_wall = wall_s if wall_s > 0 else sum(p.duration_s for p in phases)
    if eff_wall <= 0:
        return [("prep", 1.0, 100.0)], False, 0.0

    # Detect phase overlap
    phases_overlap = False
    for i in range(len(phases)):
        a = phases[i]
        for j in range(i + 1, len(phases)):
            b = phases[j]
            if min(a.end_s, b.end_s) - max(a.start_s, b.start_s) > 0.5:
                phases_overlap = True
                break
        if phases_overlap:
            break

    # Sweep elementary disjoint intervals over [0, eff_wall]
    pts: set[float] = {0.0, eff_wall}
    clamped: list[tuple[float, float, str]] = []
    for p in phases:
        s0 = max(0.0, min(eff_wall, p.start_s))
        s1 = max(s0, min(eff_wall, p.end_s))
        if s1 > s0:
            pts.add(s0)
            pts.add(s1)
            clamped.append((s0, s1, p.category))

    sorted_pts = sorted(pts)
    cat_totals: dict[str, float] = {}
    covered_s = 0.0
    for a, b in zip(sorted_pts, sorted_pts[1:]):
        dt = b - a
        if dt <= 1e-6:
            continue
        mid = (a + b) / 2.0
        active_cats = [cat for s0, s1, cat in clamped if s0 <= mid <= s1]
        if not active_cats:
            cat_totals["wait"] = cat_totals.get("wait", 0.0) + dt
        else:
            covered_s += dt
            share = dt / len(active_cats)
            for c in active_cats:
                cat_totals[c] = cat_totals.get(c, 0.0) + share

    idle_gap_s = max(0.0, eff_wall - covered_s)
    total = sum(cat_totals.values()) or eff_wall
    cat_order = ("think", "review", "build", "ship", "prep", "wait")
    shares: list[tuple[str, float, float]] = []
    for c in cat_order:
        val = cat_totals.get(c, 0.0)
        if val > 0.05:
            shares.append((c, val, (val / total) * 100.0))
    if not shares:
        shares = [("prep", eff_wall, 100.0)]
    return shares, phases_overlap, idle_gap_s


def _group_coverage_gaps(raw_gaps: list[Any]) -> tuple[list[str], list[_CoverageGapGroup]]:
    """Normalize and group duplicate coverage gaps by ``(code, impact/detail)``."""
    flat_strings: list[str] = []
    groups: list[_CoverageGapGroup] = []
    group_map: dict[tuple[str, str], _CoverageGapGroup] = {}

    for g in raw_gaps:
        if isinstance(g, str) and g.strip():
            txt = " ".join(g.strip().split())
            key = ("", txt)
            if key not in group_map:
                grp = _CoverageGapGroup(code="", text=txt)
                group_map[key] = grp
                groups.append(grp)
                flat_strings.append(txt)
        elif isinstance(g, dict):
            code = str(g.get("code") or g.get("kind") or "").strip()
            text = str(
                g.get("impact")
                or g.get("detail")
                or g.get("summary")
                or g.get("message")
                or ""
            ).strip()
            text = " ".join(text.split())
            actor_ref = str(
                g.get("actor_id")
                or g.get("scope")
                or g.get("session_id")
                or ""
            ).strip()
            if not (code or text):
                continue
            key = (code, text)
            grp = group_map.get(key)
            if grp is None:
                grp = _CoverageGapGroup(code=code, text=text)
                group_map[key] = grp
                groups.append(grp)
                flat_label = f"{code}: {text}" if code and text else (text or code)
                flat_strings.append(flat_label)
            if actor_ref and actor_ref not in grp.actors:
                grp.actors.append(actor_ref)

    return flat_strings, groups


def _fold_dense_lanes(
    lanes: list[_LaneItem],
    phase_map: dict[str, _PhaseItem],
    max_lanes_budget: int | None = None,
) -> list[_LaneItem]:
    """Deterministically keep fastest + straggler + critical + badged lanes per fanout phase,
    folding unbadged non-critical siblings in the same phase into a summary lane.
    """
    by_phase: dict[str, list[int]] = {}
    for idx, lane in enumerate(lanes):
        if lane.is_coordinator or lane.is_folded or not lane.group_phase_id:
            continue
        by_phase.setdefault(lane.group_phase_id, []).append(idx)

    fold_indices: dict[str, list[int]] = {}
    for pid, idxs in by_phase.items():
        if len(idxs) < 4:
            continue
        durations = [(sum(s.duration_s for s in lanes[i].spans), i) for i in idxs]
        fastest_idx = min(durations, key=lambda pair: (pair[0], pair[1]))[1]
        slowest_idx = max(durations, key=lambda pair: (pair[0], pair[1]))[1]

        to_fold: list[int] = []
        for i in idxs:
            lane = lanes[i]
            keep = (
                i in (fastest_idx, slowest_idx)
                or any(s.is_critical or s.is_straggler or bool(s.badges) for s in lane.spans)
            )
            if not keep:
                to_fold.append(i)
        if len(to_fold) >= 2:
            fold_indices[pid] = to_fold

    folded_set = {i for idxs in fold_indices.values() for i in idxs}
    result: list[_LaneItem] = []
    emitted_summary: set[str] = set()

    def _make_summary_lane(pid: str) -> _LaneItem | None:
        group_lanes = [lanes[i] for i in fold_indices[pid]]
        all_spans = [s for gl in group_lanes for s in gl.spans]
        if not all_spans:
            return None
        durs = [sum(s.duration_s for s in gl.spans) for gl in group_lanes]
        min_d, max_d = min(durs), max(durs)
        start_s = min(s.start_s for s in all_spans)
        end_s = max(s.end_s for s in all_spans)
        cat = all_spans[0].category
        p = phase_map.get(pid)
        glabel = p.label if p else group_lanes[0].group_label
        summary_span = _SpanItem(
            span_id=f"folded:{pid}",
            actor_id=f"folded:{pid}",
            lane_key=f"folded:{pid}",
            phase_id=pid,
            role="other",
            category=cat,
            start_s=start_s,
            end_s=end_s,
            duration_s=max(0.0, end_s - start_s),
            is_critical=False,
            is_straggler=False,
            straggler_tail_s=0.0,
            wait_s=0.0,
            badges=[],
        )
        return _LaneItem(
            lane_key=f"folded:{pid}",
            role_label=f"+{len(group_lanes)} 同质并行",
            model_key=f"{schema.format_duration(min_d)}–{schema.format_duration(max_d)}",
            group_phase_id=pid,
            group_label=glabel,
            is_coordinator=False,
            is_folded=True,
            folded_count=len(group_lanes),
            spans=[summary_span],
        )

    last_kept_in_phase: dict[str, int] = {}
    for pid, idxs in by_phase.items():
        if pid not in fold_indices:
            continue
        kept_idxs = [i for i in idxs if i not in folded_set]
        if kept_idxs:
            last_kept_in_phase[pid] = kept_idxs[-1]

    for idx, lane in enumerate(lanes):
        pid = lane.group_phase_id or ""
        if (
            pid in last_kept_in_phase
            and idx == last_kept_in_phase[pid]
            and pid not in emitted_summary
        ):
            emitted_summary.add(pid)
            summary_lane = _make_summary_lane(pid)
            if summary_lane is not None:
                result.append(summary_lane)
        if idx not in folded_set:
            result.append(lane)
    for pid in fold_indices:
        if pid not in emitted_summary:
            emitted_summary.add(pid)
            summary_lane = _make_summary_lane(pid)
            if summary_lane is not None:
                result.append(summary_lane)

    if max_lanes_budget is not None and len(result) > max_lanes_budget:
        keep_cap = max(3, max_lanes_budget - 1)

        def _priority(item: tuple[int, _LaneItem]) -> tuple[int, int, int, float]:
            _orig_i, ln = item
            has_crit = 1 if (ln.is_coordinator or any(s.is_critical for s in ln.spans)) else 0
            has_strag = 1 if any(s.is_straggler for s in ln.spans) else 0
            has_badge = 1 if any(s.badges for s in ln.spans) else 0
            dur = sum(s.duration_s for s in ln.spans)
            return (has_crit, has_strag, has_badge, dur)

        ranked = sorted(enumerate(result), key=_priority, reverse=True)
        keep_ids = {i for i, _ in ranked[:keep_cap]}
        dropped = [ln for i, ln in enumerate(result) if i not in keep_ids]
        kept = [ln for i, ln in enumerate(result) if i in keep_ids]

        drop_spans = [s for ln in dropped for s in ln.spans]
        if drop_spans:
            drop_durs = [sum(s.duration_s for s in ln.spans) for ln in dropped]
            folded_total = sum(ln.folded_count if ln.is_folded else 1 for ln in dropped)
            kept.append(
                _LaneItem(
                    lane_key="folded:overflow",
                    role_label=f"+{folded_total} 其余泳道",
                    model_key=f"{schema.format_duration(min(drop_durs))}–{schema.format_duration(max(drop_durs))}",
                    group_phase_id=None,
                    group_label="其余汇总",
                    is_coordinator=False,
                    is_folded=True,
                    folded_count=folded_total,
                    spans=[
                        _SpanItem(
                            span_id="folded:overflow",
                            actor_id="folded:overflow",
                            lane_key="folded:overflow",
                            phase_id=None,
                            role="other",
                            category="prep",
                            start_s=min(s.start_s for s in drop_spans),
                            end_s=max(s.end_s for s in drop_spans),
                            duration_s=max(
                                0.0,
                                max(s.end_s for s in drop_spans)
                                - min(s.start_s for s in drop_spans),
                            ),
                            is_critical=False,
                            is_straggler=False,
                            straggler_tail_s=0.0,
                            wait_s=0.0,
                            badges=[],
                        )
                    ],
                )
            )
        result = kept

    return result


def _prepare_run(run: dict[str, Any]) -> _PreparedRun:
    run_id = str(run.get("run_id") or "postmortem").strip()
    title = str(run.get("title") or run_id).strip()
    task_kind = str(run.get("task_kind") or "other").strip()
    outcome = str(run.get("outcome") or "completed").strip()

    timing = run.get("timing") if isinstance(run.get("timing"), dict) else {}
    raw_started = timing.get("started_at")
    raw_ended = timing.get("ended_at")
    started_dt = schema.parse_iso_ts(raw_started)
    ended_dt = schema.parse_iso_ts(raw_ended)
    started_display_dt = _display_dt(started_dt, raw_started)
    ended_display_dt = _display_dt(ended_dt, raw_ended)

    raw_wall = timing.get("wall_s")
    if isinstance(raw_wall, (int, float)) and not isinstance(raw_wall, bool) and raw_wall >= 0:
        wall_s = float(raw_wall)
    elif started_dt and ended_dt and (started_dt.tzinfo is None) == (ended_dt.tzinfo is None):
        wall_s = max(0.0, (ended_dt - started_dt).total_seconds())
    else:
        wall_s = 0.0

    raw_active = timing.get("active_compute_s")
    active_compute_s = (
        float(raw_active)
        if isinstance(raw_active, (int, float)) and not isinstance(raw_active, bool) and raw_active >= 0
        else None
    )
    raw_speedup = timing.get("parallel_speedup")
    parallel_speedup = (
        float(raw_speedup)
        if isinstance(raw_speedup, (int, float)) and not isinstance(raw_speedup, bool) and raw_speedup > 0
        else (round(active_compute_s / wall_s, 2) if active_compute_s and wall_s > 0 else None)
    )
    raw_hwait = timing.get("human_wait_s")
    human_wait_s = (
        float(raw_hwait)
        if isinstance(raw_hwait, (int, float)) and not isinstance(raw_hwait, bool) and raw_hwait >= 0
        else None
    )

    critical_ids = {
        str(x) for x in (timing.get("critical_path") or []) if isinstance(x, str)
    }

    # Strict straggler tail lookup: ONLY real positive tail_over_median_s > 0 (P1-19).
    straggler_lookup: dict[tuple[str, str], float] = {}
    raw_stragglers = timing.get("stragglers") or []
    if isinstance(raw_stragglers, list):
        for st in raw_stragglers:
            if not isinstance(st, dict):
                continue
            pid = str(st.get("phase_id") or "")
            aid = str(st.get("slowest_actor_id") or "")
            tail_raw = st.get("tail_over_median_s")
            tail_val = 0.0
            if isinstance(tail_raw, (int, float)) and not isinstance(tail_raw, bool):
                tail_val = float(tail_raw)
            else:
                mx = st.get("max_s")
                md = st.get("median_s")
                if (
                    isinstance(mx, (int, float))
                    and not isinstance(mx, bool)
                    and isinstance(md, (int, float))
                    and not isinstance(md, bool)
                ):
                    tail_val = float(mx) - float(md)
            if pid and aid and tail_val > 0.0:
                straggler_lookup[(pid, aid)] = tail_val

    topology = run.get("topology") if isinstance(run.get("topology"), dict) else {}
    shape_signature = str(topology.get("shape_signature") or "").strip()
    review_fix_cycles = int(topology.get("review_fix_cycles") or 0)

    raw_actors = run.get("actors") if isinstance(run.get("actors"), list) else []
    actor_map: dict[str, dict[str, Any]] = {}
    for a in raw_actors:
        if isinstance(a, dict) and a.get("actor_id"):
            actor_map[str(a["actor_id"])] = a

    # 1. Phases
    raw_phases = topology.get("phases") if isinstance(topology.get("phases"), list) else []
    phases: list[_PhaseItem] = []
    cursor_s = 0.0
    for idx, p in enumerate(raw_phases, start=1):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or f"p{idx}")
        p_idx = int(p.get("index") or idx)
        label = str(p.get("label") or pid).strip()
        cat = _normalize_category(p.get("category"), fallback="prep")
        topo = str(p.get("topology") or "serial").strip()
        if topo not in TOPOLOGY_GLYPH:
            topo = "serial"
        dur_raw = p.get("duration_s")
        dur_val = (
            float(dur_raw)
            if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool) and dur_raw >= 0
            else None
        )
        p_start = _offset_sec(p.get("started_at"), started_dt, cursor_s)
        if p.get("ended_at") and started_dt is not None:
            p_end = _offset_sec(p.get("ended_at"), started_dt, p_start + (dur_val or 0.0))
        elif dur_val is not None:
            p_end = p_start + dur_val
        else:
            p_end = p_start
        if p_end < p_start:
            p_end = p_start
        duration_s = dur_val if dur_val is not None else max(0.0, p_end - p_start)
        if p_end == p_start and duration_s > 0:
            p_end = p_start + duration_s
        cursor_s = max(cursor_s, p_end)
        rw_from = p.get("rework_from_phase")
        phases.append(
            _PhaseItem(
                id=pid,
                index=p_idx,
                label=label,
                category=cat,
                topology=topo,
                start_s=p_start,
                end_s=p_end,
                duration_s=duration_s,
                rework_from_phase=str(rw_from) if isinstance(rw_from, str) and rw_from.strip() else None,
            )
        )

    if not phases:
        eff_dur = wall_s if wall_s > 0 else 1.0
        phases = [
            _PhaseItem(
                id="p1",
                index=1,
                label="全流程",
                category="build",
                topology="serial",
                start_s=0.0,
                end_s=eff_dur,
                duration_s=wall_s,
            )
        ]

    phases.sort(key=lambda item: (item.index, item.start_s))
    for new_i, p in enumerate(phases, start=1):
        p.index = new_i
    phase_map = {p.id: p for p in phases}
    phase_order = {p.id: p.index for p in phases}

    raw_edges = topology.get("edges") if isinstance(topology.get("edges"), list) else []
    normal_edges, rework_arcs = _resolve_topology_edges(phases, raw_edges)

    # 2. Spans (graceful fallback to per-phase spans when spans[] is empty)
    raw_spans = run.get("spans") if isinstance(run.get("spans"), list) else []
    span_items: list[_SpanItem] = []

    if raw_spans:
        for idx, sp in enumerate(raw_spans, start=1):
            if not isinstance(sp, dict):
                continue
            sid = str(sp.get("span_id") or f"sp_{idx}")
            aid = str(sp.get("actor_id") or f"actor_{idx}")
            actor = actor_map.get(aid, {})
            lane_key = str(actor.get("lane_key") or aid)
            pid_raw = sp.get("phase_id")
            pid = str(pid_raw) if isinstance(pid_raw, str) and pid_raw in phase_map else None
            phase = phase_map.get(pid) if pid else None
            role = str(sp.get("role") or "other")
            cat = phase.category if phase else ROLE_TO_CATEGORY.get(role, "prep")

            dur_raw = sp.get("duration_s")
            dur_val = (
                float(dur_raw)
                if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool) and dur_raw >= 0
                else 0.0
            )
            fallback_start = phase.start_s if phase else 0.0
            s_start = _offset_sec(sp.get("started_at"), started_dt, fallback_start)
            if sp.get("ended_at") and started_dt is not None:
                s_end = _offset_sec(sp.get("ended_at"), started_dt, s_start + dur_val)
            else:
                s_end = s_start + dur_val
            if s_end < s_start:
                s_end = s_start + dur_val
            if dur_val <= 0 and s_end > s_start:
                dur_val = s_end - s_start
            elif s_end == s_start and dur_val > 0:
                s_end = s_start + dur_val

            is_critical = bool(sp.get("is_critical")) or (sid in critical_ids)

            # P1-19: ONLY real tail_over_median_s > 0 from timing.stragglers[] (zero 25% fallback).
            raw_tail = straggler_lookup.get((pid or "", aid), 0.0)
            is_straggler = bool(sp.get("is_straggler")) and raw_tail > 0.0
            tail_s = min(raw_tail, dur_val) if is_straggler else 0.0

            tel = sp.get("telemetry") if isinstance(sp.get("telemetry"), dict) else {}
            wait_raw = tel.get("wait_s")
            wait_s = (
                float(wait_raw)
                if isinstance(wait_raw, (int, float)) and not isinstance(wait_raw, bool) and wait_raw > 0
                else 0.0
            )
            wait_ivs = _extract_wait_intervals(tel, started_dt, s_start, s_end)

            span_items.append(
                _SpanItem(
                    span_id=sid,
                    actor_id=aid,
                    lane_key=lane_key,
                    phase_id=pid,
                    role=role,
                    category=cat,
                    start_s=s_start,
                    end_s=s_end,
                    duration_s=dur_val,
                    is_critical=is_critical,
                    is_straggler=is_straggler,
                    straggler_tail_s=tail_s,
                    wait_s=min(wait_s, dur_val) if dur_val > 0 else wait_s,
                    wait_intervals=wait_ivs,
                    badges=_extract_badges(sp),
                )
            )
    else:
        for p in phases:
            lane_key = f"phase:{p.id}"
            span_items.append(
                _SpanItem(
                    span_id=f"sp_phase_{p.id}",
                    actor_id=lane_key,
                    lane_key=lane_key,
                    phase_id=p.id,
                    role="other",
                    category=p.category,
                    start_s=p.start_s,
                    end_s=p.end_s,
                    duration_s=p.duration_s,
                    is_critical=True,
                    is_straggler=False,
                    straggler_tail_s=0.0,
                    wait_s=0.0,
                    badges=[],
                )
            )

    phase_actors: dict[str, set[str]] = {}
    for sp in span_items:
        if sp.phase_id:
            phase_actors.setdefault(sp.phase_id, set()).add(sp.actor_id)
    for p in phases:
        p.actor_count = len(phase_actors.get(p.id, set()))

    max_phase_end = max((p.end_s for p in phases), default=0.0)
    max_span_end = max((s.end_s for s in span_items), default=0.0)
    if wall_s <= 0:
        wall_s = max(max_phase_end, max_span_end)
    timeline_end_s = max(wall_s, max_phase_end, max_span_end, 1.0)

    if active_compute_s is None and raw_spans:
        total_sp_dur = sum(s.duration_s for s in span_items)
        if total_sp_dur > 0:
            active_compute_s = total_sp_dur
            if parallel_speedup is None and wall_s > 0:
                parallel_speedup = round(active_compute_s / wall_s, 2)

    # 3. Persistent actor-lane reuse
    lanes_by_key: dict[str, list[_SpanItem]] = {}
    for sp in span_items:
        lanes_by_key.setdefault(sp.lane_key, []).append(sp)

    lanes: list[_LaneItem] = []
    for lkey, lspans in lanes_by_key.items():
        lspans.sort(key=lambda s: (s.start_s, s.end_s))
        first_sp = lspans[0]
        if lkey.startswith("phase:") and first_sp.phase_id in phase_map:
            p = phase_map[first_sp.phase_id]
            lanes.append(
                _LaneItem(
                    lane_key=lkey,
                    role_label=f"{circled_num(p.index)} {p.label}",
                    model_key=CATEGORY_ZH.get(p.category, p.category),
                    group_phase_id=p.id,
                    group_label=p.label,
                    is_coordinator=False,
                    spans=lspans,
                )
            )
            continue

        actor = actor_map.get(first_sp.actor_id, {})
        is_coord = (
            first_sp.role == "coordinator"
            or actor.get("provenance") == "root"
            or any(s.role == "coordinator" for s in lspans)
        )
        raw_label = str(actor.get("label") or "").strip()
        role_short = ROLE_SHORT.get(first_sp.role, first_sp.role)
        role_label = raw_label if raw_label else role_short

        model_key = str(actor.get("canonical_key") or "").strip()
        if not model_key:
            model_key = schema.canonical_model_key(
                str(actor.get("harness") or "other"),
                actor.get("model"),
                actor.get("effort"),
            )

        first_pid = first_sp.phase_id
        glabel = phase_map[first_pid].label if first_pid and first_pid in phase_map else "协作"
        lanes.append(
            _LaneItem(
                lane_key=lkey,
                role_label=role_label,
                model_key=model_key,
                group_phase_id=first_pid,
                group_label=glabel,
                is_coordinator=is_coord,
                spans=lspans,
            )
        )

    def _lane_sort_key(ln: _LaneItem) -> tuple[int, int, float, float, str]:
        if ln.is_coordinator:
            return (0, 0, 0.0, 0.0, ln.lane_key)
        p_ord = phase_order.get(ln.group_phase_id or "", 999)
        phase = phase_map.get(ln.group_phase_id or "")
        primary_dur = ln.spans[0].duration_s if ln.spans else 0.0
        first_start = ln.spans[0].start_s if ln.spans else 0.0
        if phase and phase.topology == "fanout":
            return (1, p_ord, primary_dur, first_start, ln.lane_key)
        if phase and phase.topology == "swarm":
            start_wave = math.floor(first_start / 30.0)
            return (1, p_ord, float(start_wave), primary_dur, ln.lane_key)
        return (1, p_ord, first_start, primary_dur, ln.lane_key)

    lanes.sort(key=_lane_sort_key)
    all_lane_count = len(lanes)

    # 4. Adaptive Density Scaling
    if all_lane_count <= 4 and len(phases) <= 4:
        density_mode = "compact"
    elif all_lane_count <= 12:
        density_mode = "standard"
    else:
        density_mode = "dense"
        lanes = _fold_dense_lanes(lanes, phase_map)

    # 5. Automatic Long-Pause Axis Break (>35% wall time AND >= 600s)
    active_intervals = [(s.start_s, s.end_s) for s in span_items if s.end_s > s.start_s]
    if not active_intervals:
        active_intervals = [(p.start_s, p.end_s) for p in phases if p.end_s > p.start_s]
    axis_breaks = _detect_axis_breaks(active_intervals, timeline_end_s)

    # 6. KPI Strip (3-4 tabular KPI pills; P1-26 reads nested eval.role_metrics)
    kpis: list[tuple[str, str, str]] = [
        ("总墙钟", schema.format_duration(wall_s), "neutral")
    ]
    if parallel_speedup is not None and parallel_speedup > 1.01:
        kpis.append(("并行加速", f"{parallel_speedup:.2f}×", "teal"))
    elif active_compute_s is not None and active_compute_s > 0:
        kpis.append(("活跃算时", schema.format_duration(active_compute_s), "indigo"))
    else:
        kpis.append(("阶段数", f"{len(phases)} 阶段", "indigo"))

    factual_num = 0
    factual_den = 0
    accepted_num = 0
    accepted_den = 0
    for sp in raw_spans:
        if not isinstance(sp, dict):
            continue
        ft, fh, fa = _extract_review_metrics(sp.get("eval"))
        if ft is not None and ft > 0:
            if fh is not None:
                factual_num += fh
                factual_den += ft
            if fa is not None:
                accepted_num += fa
                accepted_den += ft

    repos = run.get("repos") if isinstance(run.get("repos"), list) else []
    total_ins = 0
    total_del = 0
    latest_repo_str = ""
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        rname = str(repo.get("name") or "").strip()
        commits = repo.get("commits") if isinstance(repo.get("commits"), list) else []
        for cm in commits:
            if not isinstance(cm, dict):
                continue
            ins = cm.get("insertions")
            dels = cm.get("deletions")
            if isinstance(ins, int) and not isinstance(ins, bool):
                total_ins += ins
            if isinstance(dels, int) and not isinstance(dels, bool):
                total_del += dels
        if rname and not latest_repo_str:
            sha = ""
            if commits and isinstance(commits[-1], dict):
                sha = str(commits[-1].get("sha") or "")[:7]
            latest_repo_str = f"{rname}@{sha}" if sha else rname

    if accepted_den > 0:
        kpis.append(("审查采纳", f"{accepted_num}/{accepted_den}", "crimson"))
    elif factual_den > 0:
        kpis.append(("审查属实", f"{factual_num}/{factual_den}", "crimson"))
    elif total_ins > 0 or total_del > 0:
        kpis.append(("代码变更", f"+{total_ins}/-{total_del}", "teal"))
    elif active_compute_s is not None and active_compute_s > 0 and kpis[-1][0] != "活跃算时":
        kpis.append(("累计算时", schema.format_duration(active_compute_s), "indigo"))

    if review_fix_cycles > 0:
        kpis.append(("审查返工", f"{review_fix_cycles} 轮", "amber"))
    elif len(kpis) < 4:
        tone = "sage" if outcome == "completed" else ("amber" if outcome == "partial" else "crimson")
        kpis.append(("交付状态", OUTCOME_ZH.get(outcome, outcome), tone))

    # 7. Disjoint wall-clock category shares (P2-19)
    category_shares, phases_overlap, idle_gap_s = _compute_wall_category_shares(
        phases, wall_s
    )

    # 8. Subtitle (local timezone / preserved explicit offset)
    sub_parts: list[str] = []
    if started_display_dt and ended_display_dt:
        if started_display_dt.date() == ended_display_dt.date():
            sub_parts.append(
                f"{started_display_dt.strftime('%Y-%m-%d %H:%M')} → "
                f"{ended_display_dt.strftime('%H:%M')}"
            )
        else:
            sub_parts.append(
                f"{started_display_dt.strftime('%Y-%m-%d %H:%M')} → "
                f"{ended_display_dt.strftime('%m-%d %H:%M')}"
            )
    elif started_display_dt:
        sub_parts.append(started_display_dt.strftime("%Y-%m-%d %H:%M"))
    if latest_repo_str:
        sub_parts.append(latest_repo_str)
    sub_parts.append(f"{len(phases)} 阶段 · {all_lane_count} 泳道")
    sub_parts.append(OUTCOME_ZH.get(outcome, outcome))
    subtitle = " · ".join(sub_parts)

    # 9. Grouped coverage gaps
    raw_gaps = run.get("coverage_gaps") if isinstance(run.get("coverage_gaps"), list) else []
    coverage_gaps, coverage_gap_groups = _group_coverage_gaps(raw_gaps)

    # 10. Takeaways: keep ALL for Markdown (P2-22), cap to 3 for SVG card
    raw_takeaways = run.get("takeaways") if isinstance(run.get("takeaways"), list) else []
    all_takeaways: list[tuple[str, str]] = []
    for tk in raw_takeaways:
        if isinstance(tk, str) and tk.strip():
            all_takeaways.append(("", tk.strip()))
        elif isinstance(tk, dict):
            lbl = str(tk.get("label") or "").strip()
            txt = str(tk.get("text") or tk.get("summary") or "").strip()
            if txt:
                all_takeaways.append((lbl, txt))

    if not all_takeaways:
        top_cats = sorted(category_shares, key=lambda item: item[2], reverse=True)
        if top_cats:
            top_desc = "、".join(
                f"「{CATEGORY_ZH.get(c, c)}」{pct:.0f}%" for c, _v, pct in top_cats[:2]
            )
            all_takeaways.append(("耗时分布", f"主要墙钟耗时集中在 {top_desc}。"))
        strag_spans = [s for s in span_items if s.is_straggler and s.straggler_tail_s > 0]
        if strag_spans:
            s0 = max(strag_spans, key=lambda s: s.duration_s)
            mkey = actor_map.get(s0.actor_id, {}).get("canonical_key") or s0.actor_id
            sp_txt = (
                f"并行加速 {parallel_speedup:.2f}×；"
                if parallel_speedup and parallel_speedup > 1.01
                else ""
            )
            all_takeaways.append(
                (
                    "长尾瓶颈",
                    f"{sp_txt}最长尾节点为 {mkey}（{schema.format_duration(s0.duration_s)}）。",
                )
            )
        elif parallel_speedup and parallel_speedup > 1.01:
            all_takeaways.append(
                (
                    "并行收益",
                    f"累计活跃算时 {schema.format_duration(active_compute_s)}，"
                    f"较墙钟加速 {parallel_speedup:.2f}×。",
                )
            )
        dec_n = len(run.get("decisions") or [])
        fric_n = len(run.get("friction") or [])
        gap_note = f"；含 {len(coverage_gap_groups)} 类覆盖缺口" if coverage_gap_groups else ""
        all_takeaways.append(
            ("复盘摘要", f"共记录 {dec_n} 项决策、{fric_n} 项摩擦{gap_note}。")
        )

    return _PreparedRun(
        run_id=run_id,
        title=title,
        task_kind=task_kind,
        outcome=outcome,
        started_dt=started_dt,
        ended_dt=ended_dt,
        started_display_dt=started_display_dt,
        ended_display_dt=ended_display_dt,
        wall_s=wall_s,
        timeline_end_s=timeline_end_s,
        active_compute_s=active_compute_s,
        parallel_speedup=parallel_speedup,
        human_wait_s=human_wait_s,
        shape_signature=shape_signature,
        review_fix_cycles=review_fix_cycles,
        phases=phases,
        normal_edges=normal_edges,
        rework_arcs=rework_arcs,
        phases_overlap=phases_overlap,
        idle_gap_s=idle_gap_s,
        lanes=lanes,
        all_lane_count=all_lane_count,
        density_mode=density_mode,
        axis_breaks=axis_breaks,
        kpis=kpis[:4],
        all_takeaways=all_takeaways,
        takeaways=all_takeaways[:3],
        category_shares=category_shares,
        subtitle=subtitle,
        coverage_gaps=coverage_gaps,
        coverage_gap_groups=coverage_gap_groups,
        actors_count=len(actor_map) or all_lane_count,
    )


# ---------------------------------------------------------------------------
# SVG primitive & layout helpers
# ---------------------------------------------------------------------------


def _top_rounded_strip_path(x: float, y: float, w: float, h: float, r: float) -> str:
    r = min(r, w / 2.0, h)
    return (
        f"M {x + r:.1f},{y:.1f} "
        f"H {x + w - r:.1f} "
        f"A {r:.1f},{r:.1f} 0 0 1 {x + w:.1f},{y + r:.1f} "
        f"V {y + h:.1f} "
        f"H {x:.1f} "
        f"V {y + r:.1f} "
        f"A {r:.1f},{r:.1f} 0 0 1 {x + r:.1f},{y:.1f} Z"
    )


def _left_rounded_cap_path(x: float, y: float, w: float, h: float, r: float) -> str:
    r = min(r, w, h / 2.0)
    return (
        f"M {x + r:.1f},{y:.1f} "
        f"H {x + w:.1f} "
        f"V {y + h:.1f} "
        f"H {x + r:.1f} "
        f"A {r:.1f},{r:.1f} 0 0 1 {x:.1f},{y + h - r:.1f} "
        f"V {y + r:.1f} "
        f"A {r:.1f},{r:.1f} 0 0 1 {x + r:.1f},{y:.1f} Z"
    )


def _format_tick_label(
    t_sec: float,
    started_display_dt: datetime | None,
    total_s: float,
    step_s: float = 60.0,
) -> str:
    show_sec = total_s < 180 or step_s < 60
    if started_display_dt is not None:
        dt = started_display_dt + timedelta(seconds=t_sec)
        if show_sec:
            return dt.strftime("%H:%M:%S")
        return dt.strftime("%H:%M")
    if show_sec:
        return f"+{int(round(t_sec))}s"
    return f"+{int(round(t_sec / 60.0))}m"


def _choose_tick_step(total_s: float, target_ticks: int = 7) -> float:
    candidates = (
        10, 15, 30, 60, 120, 180, 300, 600, 900, 1200, 1800, 3600, 7200, 14400
    )
    raw = max(1.0, total_s / max(1, target_ticks))
    for step in candidates:
        if step >= raw:
            return float(step)
    return float(math.ceil(raw / 3600.0) * 3600)


def _assign_phase_header_tracks(
    phases: list[_PhaseItem],
    mapper: _TimeMapper,
) -> tuple[dict[str, int], int]:
    """Assign non-overlapping tracks to Band 3 phase column headers."""
    track_ends: list[float] = []
    assigned: dict[str, int] = {}
    ordered = sorted(phases, key=lambda p: (p.start_s, p.end_s, p.index))
    for ph in ordered:
        px0 = mapper.to_x(ph.start_s)
        px1 = max(px0 + 1.0, mapper.to_x(ph.end_s))
        placed_t = None
        for t_i, prev_end in enumerate(track_ends):
            if px0 >= prev_end - 0.5:
                placed_t = t_i
                track_ends[t_i] = px1
                break
        if placed_t is None:
            placed_t = len(track_ends)
            track_ends.append(px1)
        assigned[ph.id] = placed_t
    return assigned, max(1, len(track_ends))


def _layout_lane_bars(
    spans: list[_SpanItem],
    mapper: _TimeMapper,
    plot_x0: float,
    plot_x1: float,
    row_y: float,
    lane_h: int,
) -> list[tuple[float, float, float, float]]:
    """Compute strictly non-overlapping ``(bx0, by0, bx1, by1)`` rectangles for a lane.

    - Handles actual time overlap by assigning vertical sub-tracks.
    - Prevents sub-pixel short-event bars from overlapping adjacent bars on the same track.
    """
    n = len(spans)
    if n == 0:
        return []

    base_bar_h = min(22.0, max(14.0, lane_h - 9.0))
    base_bar_y = row_y + (lane_h - base_bar_h) / 2.0

    # Assign vertical sub-tracks only if spans overlap in real time OR pack past plot_x1.
    track_end_t: list[float] = []
    span_tracks: list[int] = []
    for sp in spans:
        chosen = None
        for t_i, prev_t in enumerate(track_end_t):
            if sp.start_s >= prev_t - 0.05:
                chosen = t_i
                track_end_t[t_i] = sp.end_s
                break
        if chosen is None:
            chosen = len(track_end_t)
            track_end_t.append(sp.end_s)
        span_tracks.append(chosen)

    num_tracks = max(1, len(track_end_t))
    if num_tracks == 1:
        track_ys = [(base_bar_y, base_bar_h)]
    else:
        gap = 2.0
        usable_h = max(float(lane_h - 4), 12.0)
        sub_h = max(5.0, (usable_h - gap * (num_tracks - 1)) / num_tracks)
        top_y = row_y + (lane_h - (sub_h * num_tracks + gap * (num_tracks - 1))) / 2.0
        track_ys = [(top_y + i * (sub_h + gap), sub_h) for i in range(num_tracks)]

    # Compute raw x bounds per track and separate sub-pixel collisions cleanly.
    rects: list[tuple[float, float, float, float]] = [(0.0, 0.0, 0.0, 0.0)] * n
    min_w = 2.0
    min_gap = 1.0

    by_track: dict[int, list[int]] = {}
    for idx, t_i in enumerate(span_tracks):
        by_track.setdefault(t_i, []).append(idx)

    for t_i, idxs in by_track.items():
        ty, th = track_ys[t_i]
        # Pass 1: forward separation with 2px short-event marker width & 1px gap
        xs: list[list[float]] = []
        for pos, idx in enumerate(idxs):
            sp = spans[idx]
            rx0 = min(max(mapper.to_x(sp.start_s), plot_x0), plot_x1 - min_w)
            rx1 = min(max(mapper.to_x(sp.end_s), rx0 + min_w), plot_x1)
            if pos > 0:
                prev_x1 = xs[-1][1]
                if rx0 < prev_x1 + min_gap:
                    rx0 = prev_x1 + min_gap
                    if rx1 < rx0 + min_w:
                        rx1 = rx0 + min_w
            xs.append([rx0, rx1])

        # Pass 2: if right end overflowed plot_x1, pack backwards cleanly inside [plot_x0, plot_x1]
        if xs and xs[-1][1] > plot_x1:
            xs[-1][1] = plot_x1
            xs[-1][0] = min(xs[-1][0], plot_x1 - min_w)
            for pos in range(len(xs) - 2, -1, -1):
                limit_x1 = xs[pos + 1][0] - min_gap
                if xs[pos][1] > limit_x1:
                    shift = xs[pos][1] - limit_x1
                    xs[pos][1] = limit_x1
                    xs[pos][0] = max(plot_x0, xs[pos][0] - shift)
                    if xs[pos][1] < xs[pos][0] + 1.0:
                        xs[pos][0] = max(plot_x0, xs[pos][1] - 1.0)

        for idx, (bx0, bx1) in zip(idxs, xs):
            rects[idx] = (bx0, ty, bx1, ty + th)

    return rects


def _has_css_var_in_svg_tree(root: ET.Element) -> bool:
    """Inspect ONLY ``<style>`` content and presentation/style attributes for CSS ``var(--``."""
    prose_attrs = {"aria-label", "data-lane", "data-role", "data-phase", "data-audit", "id"}
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag == "style" and elem.text and _CSS_VAR_RE.search(elem.text):
            return True
        for attr_name, attr_val in elem.attrib.items():
            lname = attr_name.rsplit("}", 1)[-1].lower()
            if lname in prose_attrs:
                continue
            if _CSS_VAR_RE.search(attr_val):
                return True
    return False


# ---------------------------------------------------------------------------
# 4-Band Dual-Track SVG Builder
# ---------------------------------------------------------------------------


def build_svg(run: dict[str, Any], theme: str = "light") -> tuple[str, dict[str, Any]]:
    """Build deterministic 4-band dual-track SVG and run machine geometry audit."""
    if theme not in VALID_THEMES:
        raise ValueError(f"theme must be one of {VALID_THEMES}, got {theme!r}")

    pal = PALETTES[theme]
    prep = _prepare_run(run)

    if prep.density_mode == "compact":
        canvas_w = 1280
        lane_h = 38
    elif prep.density_mode == "standard":
        canvas_w = 1440
        lane_h = 30
    else:
        canvas_w = 1440
        lane_h = 26

    margin_x = 28
    margin_top = 20
    margin_bottom = 20
    band_gap = 14
    inner_w = canvas_w - 2 * margin_x

    # Pre-plan Band 2 layout (single or 2-row for 1..20+ phases)
    n_phases = len(prep.phases)
    chip_h = 46
    b2_pad_x = 16
    b2_avail_w = inner_w - 2 * b2_pad_x
    if n_phases <= 11:
        b2_rows = 1
        b2_per_row = n_phases
    else:
        b2_rows = 2
        b2_per_row = math.ceil(n_phases / 2)

    p_idx_map = {ph.id: i for i, ph in enumerate(prep.phases)}
    p_row_idx = {ph.id: i // b2_per_row for i, ph in enumerate(prep.phases)}

    has_row0_rework = any(
        p_row_idx.get(fp) == 0 and p_row_idx.get(tp) == 0 for fp, tp, _ in prep.rework_arcs
    )
    has_row1_rework = b2_rows > 1 and any(
        p_row_idx.get(fp) == 1 and p_row_idx.get(tp) == 1 for fp, tp, _ in prep.rework_arcs
    )
    has_cross_row_rework = b2_rows > 1 and any(
        p_row_idx.get(fp) != p_row_idx.get(tp) for fp, tp, _ in prep.rework_arcs
    )
    non_adj_normal = [
        (fp, tp, ek)
        for fp, tp, ek in prep.normal_edges
        if p_idx_map.get(tp, -99) != p_idx_map.get(fp, -1) + 1
    ]
    row0_bypass_cnt = sum(
        1 for fp, tp, _ in non_adj_normal if p_row_idx.get(fp) == 0 and p_row_idx.get(tp) == 0
    )
    bottom_bypass_cnt = sum(
        1
        for fp, tp, _ in non_adj_normal
        if p_row_idx.get(fp) == b2_rows - 1 and p_row_idx.get(tp) == b2_rows - 1
    )

    b2_row_gap = 0
    if b2_rows > 1:
        b2_row_gap = 48 if (has_row1_rework or has_cross_row_rework or row0_bypass_cnt > 0) else 28
    arc_headroom = 0
    if has_row0_rework:
        row0_arc_cnt = sum(
            1 for fp, tp, _ in prep.rework_arcs if p_row_idx.get(fp) == 0 and p_row_idx.get(tp) == 0
        )
        arc_headroom = 30 + max(0, min(row0_arc_cnt, 3) - 1) * 16
    elif prep.rework_arcs and b2_rows == 1:
        arc_headroom = 30 + max(0, min(len(prep.rework_arcs), 3) - 1) * 16

    bypass_footroom = (16 + min(bottom_bypass_cnt, 3) * 10) if bottom_bypass_cnt > 0 else 0
    band2_h = (
        34
        + arc_headroom
        + b2_rows * chip_h
        + (b2_rows - 1) * b2_row_gap
        + bypass_footroom
        + 14
    )

    band1_h = 84

    # Pre-plan Band 4 height
    left_card_w = int(round((inner_w - 14) * 0.44))
    right_card_w = inner_w - 14 - left_card_w

    left_inner_w = left_card_w - 28
    legend_rows: list[list[tuple[str, str, float]]] = [[]]
    cur_leg_w = 0.0
    for cat, _val, pct in prep.category_shares:
        lbl = f"{CATEGORY_ZH.get(cat, cat)} {pct:.0f}%"
        item_w = 12 + measure_text_px(lbl, 10.0) + 12
        if legend_rows[-1] and cur_leg_w + item_w > left_inner_w:
            legend_rows.append([])
            cur_leg_w = 0.0
        legend_rows[-1].append((cat, lbl, item_w))
        cur_leg_w += item_w

    if prep.active_compute_s is not None and prep.active_compute_s > 0:
        cap_parts = [
            f"累计活跃算时 {schema.format_duration(prep.active_compute_s)}",
            f"墙钟 {schema.format_duration(prep.wall_s)}",
        ]
        if prep.parallel_speedup is not None and prep.parallel_speedup > 1.01:
            cap_parts.append(f"并行加速 {prep.parallel_speedup:.2f}×")
        if prep.human_wait_s is not None and prep.human_wait_s > 0:
            cap_parts.append(f"人工等待 {schema.format_duration(prep.human_wait_s)}")
        caption_text = " · ".join(cap_parts)
    else:
        caption_text = (
            f"总墙钟 {schema.format_duration(prep.wall_s)} · "
            f"{len(prep.phases)} 阶段 · {prep.actors_count} 参与者"
        )
    caption_lines = wrap_text_lines(caption_text, left_inner_w, 10.5, max_lines=2)
    left_needed_h = 34 + 22 + 10 + len(legend_rows) * 16 + 6 + len(caption_lines) * 15 + 12

    right_inner_w = right_card_w - 28
    wrapped_takeaways: list[tuple[str, list[str]]] = []
    right_lines_total = 0
    for lbl, txt in prep.takeaways:
        full_bullet = f"{lbl}：{txt}" if lbl else txt
        lines = wrap_text_lines(full_bullet, right_inner_w - 14, 11.0, max_lines=2)
        if lines:
            wrapped_takeaways.append((lbl, lines))
            right_lines_total += len(lines)
    right_needed_h = 34 + right_lines_total * 16 + max(0, len(wrapped_takeaways) - 1) * 5 + 14

    band4_h = max(116, left_needed_h, right_needed_h)

    # Adaptive left rail width in [220, 310]px (computed before Band 3 header track count)
    max_role_px = max(
        (measure_text_px(ln.role_label, 11.0) for ln in prep.lanes),
        default=68.0,
    )
    max_model_px = max(
        (measure_text_px(ln.model_key, 9.5, mono=True) + 14.0 for ln in prep.lanes),
        default=120.0,
    )
    role_col_w = min(max(72.0, math.ceil(max_role_px + 8.0)), 112.0)
    desired_rail = 14.0 + role_col_w + 8.0 + min(max_model_px, 182.0) + 12.0
    rail_w = int(min(310, max(220, math.ceil(desired_rail))))
    pill_col_w = max(92.0, rail_w - 14.0 - role_col_w - 8.0 - 12.0)

    plot_x0 = float(margin_x + rail_w)
    plot_x1 = float(margin_x + inner_w - 16)
    plot_w = plot_x1 - plot_x0
    mapper = _TimeMapper(prep.timeline_end_s, plot_x0, plot_w, prep.axis_breaks)
    phase_tracks, phase_track_count = _assign_phase_header_tracks(prep.phases, mapper)
    phase_track_h = 22 if phase_track_count == 1 else 18
    phase_strip_total_h = phase_track_count * phase_track_h

    def _build_band3_rows(
        lane_list: list[_LaneItem],
        use_group_headers: bool,
    ) -> list[tuple[str, Any]]:
        rows: list[tuple[str, Any]] = []
        distinct_groups = {
            ln.group_phase_id for ln in lane_list if not ln.is_coordinator and ln.group_phase_id
        }
        allow_sep = use_group_headers and len(distinct_groups) >= 2 and len(lane_list) >= 5
        last_gid: str | None = None
        for ln in lane_list:
            if allow_sep and not ln.is_coordinator and ln.group_phase_id != last_gid:
                gid = ln.group_phase_id
                last_gid = gid
                ph = next((p for p in prep.phases if p.id == gid), None)
                if ph is not None:
                    g_glyph = TOPOLOGY_GLYPH.get(ph.topology, "●")
                    g_suffix = f" ({g_glyph}{ph.actor_count})" if ph.actor_count >= 2 else ""
                    g_title = f"{circled_num(ph.index)} {ph.label}{g_suffix}"
                else:
                    g_title = ln.group_label
                rows.append(("sep", (g_title, ph.category if ph else "prep")))
            rows.append(("lane", ln))
        return rows

    b3_header_h = 30 + phase_strip_total_h + 4
    b3_legend_h = 30
    b3_sep_h = 20

    use_sep = prep.density_mode != "compact"
    b3_rows = _build_band3_rows(prep.lanes, use_sep)

    def _compute_total_h(rows: list[tuple[str, Any]], cur_lane_h: int, cur_sep_h: int) -> tuple[int, int]:
        body_h = sum(cur_sep_h if kind == "sep" else cur_lane_h for kind, _ in rows)
        b3_h = b3_header_h + body_h + b3_legend_h + 10
        tot = margin_top + band1_h + band_gap + band2_h + band_gap + b3_h + band_gap + band4_h + margin_bottom
        return b3_h, tot

    band3_h, canvas_h = _compute_total_h(b3_rows, lane_h, b3_sep_h)

    if prep.density_mode == "dense" and canvas_h > 1500:
        use_sep = False
        lane_h = 23
        b3_rows = _build_band3_rows(prep.lanes, False)
        band3_h, canvas_h = _compute_total_h(b3_rows, lane_h, b3_sep_h)
        if canvas_h > 1500:
            fixed_other = (
                margin_top + band1_h + band_gap + band2_h + band_gap
                + b3_header_h + b3_legend_h + 10 + band_gap + band4_h + margin_bottom
            )
            max_lanes = max(4, (1500 - fixed_other) // lane_h)
            phase_map_tmp = {p.id: p for p in prep.phases}
            prep.lanes = _fold_dense_lanes(prep.lanes, phase_map_tmp, max_lanes_budget=max_lanes)
            b3_rows = _build_band3_rows(prep.lanes, False)
            band3_h, canvas_h = _compute_total_h(b3_rows, lane_h, b3_sep_h)

    audit = _GeometryAudit(canvas_w, canvas_h)
    parts: list[str] = []

    sans_esc = xml_escape(FONT_SANS)
    mono_esc = xml_escape(FONT_MONO)

    parts.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{canvas_w}" height="{canvas_h}" '
        f'viewBox="0 0 {canvas_w} {canvas_h}" '
        f'role="img" aria-label="{xml_escape(prep.title)}">'
    )
    parts.append("<defs>")
    parts.append(
        f'  <pattern id="bg-dots" width="24" height="24" patternUnits="userSpaceOnUse">'
        f'<circle cx="12" cy="12" r="0.9" fill="{pal["dot_color"]}" fill-opacity="{pal["dot_opacity"]}"/>'
        f"</pattern>"
    )
    parts.append(
        f'  <pattern id="hatch-straggler" width="8" height="8" '
        f'patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        f'<rect width="8" height="8" fill="{pal["rework_accent"]}" fill-opacity="0.18"/>'
        f'<line x1="0" y1="0" x2="0" y2="8" stroke="{pal["rework_accent"]}" '
        f'stroke-width="2.4" stroke-opacity="0.58"/>'
        f"</pattern>"
    )
    parts.append(
        f'  <pattern id="hatch-wait" width="6" height="6" '
        f'patternUnits="userSpaceOnUse" patternTransform="rotate(-45)">'
        f'<line x1="0" y1="0" x2="0" y2="6" stroke="{pal["hatch_wait_stroke"]}" '
        f'stroke-width="1.4" stroke-opacity="0.45"/>'
        f"</pattern>"
    )
    parts.append("</defs>")

    parts.append(f'<rect x="0" y="0" width="{canvas_w}" height="{canvas_h}" fill="{pal["canvas_bg"]}"/>')
    parts.append(f'<rect x="0" y="0" width="{canvas_w}" height="{canvas_h}" fill="url(#bg-dots)"/>')

    cur_y = margin_top

    # =========================================================================
    # BAND 1: Header & KPI Strip
    # =========================================================================
    b1_x, b1_y, b1_w, b1_h = margin_x, cur_y, inner_w, band1_h
    audit.record_box("bands", b1_x, b1_y, b1_x + b1_w, b1_y + b1_h)
    parts.append(
        f'<rect x="{b1_x}" y="{b1_y}" width="{b1_w}" height="{b1_h}" rx="10" '
        f'fill="{pal["card_bg"]}" stroke="{pal["card_border"]}" stroke-width="1"/>'
    )
    seg_x = float(b1_x + 12)
    seg_total_w = float(b1_w - 24)
    for idx_c, (cat, _v, pct) in enumerate(prep.category_shares):
        is_last_c = idx_c == len(prep.category_shares) - 1
        sw = (b1_x + 12 + seg_total_w - seg_x) if is_last_c else seg_total_w * (pct / 100.0)
        if sw > 0.5:
            cat_fill = pal["categories"][cat]["solid"]
            parts.append(
                f'<rect x="{seg_x:.1f}" y="{b1_y + 1}" width="{sw:.1f}" height="3" fill="{cat_fill}"/>'
            )
            seg_x += sw

    kpi_specs: list[tuple[str, str, str, float]] = []
    for klbl, kval, ktone in prep.kpis:
        pw = max(
            98.0,
            math.ceil(
                max(
                    measure_text_px(klbl, 10.0),
                    measure_text_px(kval, 16.0, mono=True),
                )
                + 28.0
            ),
        )
        kpi_specs.append((klbl, kval, ktone, pw))

    kpi_gap = 10.0
    while len(kpi_specs) > 3 and (
        sum(k[3] for k in kpi_specs) + kpi_gap * (len(kpi_specs) - 1) > b1_w * 0.48
    ):
        kpi_specs.pop()

    total_kpi_w = sum(k[3] for k in kpi_specs) + kpi_gap * max(0, len(kpi_specs) - 1)
    kpi_x = b1_x + b1_w - 16 - total_kpi_w
    kpi_y = b1_y + 18
    kpi_h = 48
    title_avail_w = max(180.0, kpi_x - (b1_x + 18) - 18)

    title_text = truncate_text(prep.title, title_avail_w, 20.0)
    title_y = b1_y + 39
    audit.record_text(
        b1_x + 18,
        title_y,
        title_text,
        20.0,
        box=(b1_x + 14, b1_y + 8, kpi_x - 8, b1_y + b1_h - 6),
    )
    parts.append(
        f'<text x="{b1_x + 18}" y="{title_y}" font-family="{sans_esc}" '
        f'font-size="20" font-weight="700" fill="{pal["ink_primary"]}">'
        f"{xml_escape(title_text)}</text>"
    )

    sub_text = truncate_text(prep.subtitle, title_avail_w, 12.0)
    sub_y = b1_y + 64
    audit.record_text(
        b1_x + 18,
        sub_y,
        sub_text,
        12.0,
        box=(b1_x + 14, b1_y + 42, kpi_x - 8, b1_y + b1_h - 4),
    )
    parts.append(
        f'<text x="{b1_x + 18}" y="{sub_y}" font-family="{sans_esc}" '
        f'font-size="12" fill="{pal["ink_secondary"]}">'
        f"{xml_escape(sub_text)}</text>"
    )

    px_cursor = kpi_x
    for klbl, kval, ktone, pw in kpi_specs:
        accent = pal["kpi_accents"].get(ktone, pal["kpi_accents"]["neutral"])
        audit.record_box("kpi", px_cursor, kpi_y, px_cursor + pw, kpi_y + kpi_h)
        parts.append(
            f'<rect x="{px_cursor:.1f}" y="{kpi_y}" width="{pw:.1f}" height="{kpi_h}" rx="7" '
            f'fill="{pal["pill_bg"]}" stroke="{pal["pill_border"]}" stroke-width="1"/>'
        )
        parts.append(
            f'<path d="{_left_rounded_cap_path(px_cursor, kpi_y, 3.5, kpi_h, 7)}" fill="{accent}"/>'
        )
        klbl_fit = truncate_text(klbl, pw - 18, 10.0)
        kval_fit = truncate_text(kval, pw - 18, 16.0, mono=True)
        audit.record_text(
            px_cursor + 12,
            kpi_y + 17,
            klbl_fit,
            10.0,
            box=(px_cursor + 6, kpi_y + 2, px_cursor + pw - 4, kpi_y + 24),
        )
        audit.record_text(
            px_cursor + 12,
            kpi_y + 39,
            kval_fit,
            16.0,
            mono=True,
            box=(px_cursor + 6, kpi_y + 20, px_cursor + pw - 4, kpi_y + kpi_h - 2),
        )
        parts.append(
            f'<text x="{px_cursor + 12:.1f}" y="{kpi_y + 17}" '
            f'font-family="{sans_esc}" font-size="10" '
            f'fill="{pal["ink_muted"]}">{xml_escape(klbl_fit)}</text>'
        )
        parts.append(
            f'<text x="{px_cursor + 12:.1f}" y="{kpi_y + 39}" '
            f'font-family="{mono_esc}" font-size="16" font-weight="700" '
            f'fill="{pal["ink_primary"]}">{xml_escape(kval_fit)}</text>'
        )
        px_cursor += pw + kpi_gap

    cur_y += band1_h + band_gap

    # =========================================================================
    # BAND 2: Macro Topology Ribbon (renders real topology.edges[] + rework arcs)
    # =========================================================================
    b2_x, b2_y, b2_w, b2_h = margin_x, cur_y, inner_w, band2_h
    audit.record_box("bands", b2_x, b2_y, b2_x + b2_w, b2_y + b2_h)
    parts.append(
        f'<rect x="{b2_x}" y="{b2_y}" width="{b2_w}" height="{b2_h}" rx="10" '
        f'fill="{pal["card_bg"]}" stroke="{pal["card_border"]}" stroke-width="1"/>'
    )

    b2_title = "宏观拓扑流程"
    audit.record_text(
        b2_x + 16,
        b2_y + 21,
        b2_title,
        11.0,
        box=(b2_x + 12, b2_y + 6, b2_x + 140, b2_y + 28),
    )
    parts.append(
        f'<text x="{b2_x + 16}" y="{b2_y + 21}" font-family="{sans_esc}" '
        f'font-size="11" font-weight="700" fill="{pal["ink_secondary"]}">{b2_title}</text>'
    )

    if prep.shape_signature:
        sig_max_w = b2_w - 170
        sig_fit = truncate_text(prep.shape_signature, sig_max_w - 16, 10.0, mono=True)
        sig_pill_w = measure_text_px(sig_fit, 10.0, mono=True) + 16.0
        sig_pill_x = b2_x + b2_w - 16 - sig_pill_w
        parts.append(
            f'<rect x="{sig_pill_x:.1f}" y="{b2_y + 9}" width="{sig_pill_w:.1f}" height="18" rx="4" '
            f'fill="{pal["mono_pill_bg"]}" stroke="{pal["mono_pill_border"]}" stroke-width="0.8"/>'
        )
        audit.record_text(
            sig_pill_x + 8,
            b2_y + 21,
            sig_fit,
            10.0,
            mono=True,
            box=(sig_pill_x, b2_y + 8, sig_pill_x + sig_pill_w, b2_y + 28),
        )
        parts.append(
            f'<text x="{sig_pill_x + 8:.1f}" y="{b2_y + 21}" '
            f'font-family="{mono_esc}" font-size="10" '
            f'fill="{pal["mono_pill_ink"]}">{xml_escape(sig_fit)}</text>'
        )

    arrow_gap = 20.0 if b2_per_row <= 6 else (14.0 if b2_per_row <= 9 else 11.0)
    raw_chip_w = (b2_avail_w - arrow_gap * max(0, b2_per_row - 1)) / max(1, b2_per_row)
    chip_w = min(220.0, raw_chip_w) if n_phases <= 4 else raw_chip_w
    chips_y0 = b2_y + 34 + arc_headroom

    chip_coords: dict[str, tuple[float, float, float, float, int, int]] = {}
    for i, ph in enumerate(prep.phases):
        row_i = i // b2_per_row
        col_i = i % b2_per_row
        cx = b2_x + b2_pad_x + col_i * (chip_w + arrow_gap)
        cy = chips_y0 + row_i * (chip_h + b2_row_gap)
        chip_coords[ph.id] = (cx, cy, chip_w, float(chip_h), row_i, col_i)
        audit.record_box("phase_chips", cx, cy, cx + chip_w, cy + chip_h)

        cat_pal = pal["categories"][ph.category]
        parts.append(
            f'<rect data-audit="phase-chip" data-phase="{xml_escape(ph.id)}" '
            f'x="{cx:.1f}" y="{cy:.1f}" width="{chip_w:.1f}" height="{chip_h}" rx="7" '
            f'fill="{pal["card_bg_alt"]}" stroke="{pal["card_border"]}" stroke-width="1"/>'
        )
        parts.append(
            f'<path d="{_top_rounded_strip_path(cx, cy, chip_w, 3.5, 7)}" fill="{cat_pal["solid"]}"/>'
        )

        l1 = truncate_text(f"{circled_num(ph.index)} {ph.label}", chip_w - 16, 11.5)
        audit.record_text(
            cx + 8,
            cy + 20,
            l1,
            11.5,
            box=(cx + 4, cy + 5, cx + chip_w - 4, cy + 26),
        )
        parts.append(
            f'<text x="{cx + 8:.1f}" y="{cy + 20:.1f}" font-family="{sans_esc}" '
            f'font-size="11.5" font-weight="600" fill="{pal["ink_primary"]}">'
            f"{xml_escape(l1)}</text>"
        )

        glyph = TOPOLOGY_GLYPH.get(ph.topology, "●")
        if ph.topology in ("fanout", "swarm") and ph.actor_count >= 2:
            meta = f"{glyph}{ph.actor_count} · {schema.format_duration(ph.duration_s)}"
        else:
            meta = f"{glyph} {schema.format_duration(ph.duration_s)}"
        l2 = truncate_text(meta, chip_w - 16, 10.0, mono=True)
        audit.record_text(
            cx + 8,
            cy + 37,
            l2,
            10.0,
            mono=True,
            box=(cx + 4, cy + 24, cx + chip_w - 4, cy + chip_h - 2),
        )
        parts.append(
            f'<text x="{cx + 8:.1f}" y="{cy + 37:.1f}" font-family="{mono_esc}" '
            f'font-size="10" fill="{pal["ink_secondary"]}">{xml_escape(l2)}</text>'
        )

    # Render REAL normal edges (P2-18) without fabricating sequential arrows for branches
    bypass_slot_by_row: dict[int, int] = {0: 0, 1: 0}
    corridor_top = chips_y0 + chip_h
    corridor_bot = chips_y0 + chip_h + b2_row_gap
    for fp, tp, ekind in prep.normal_edges:
        if fp not in chip_coords or tp not in chip_coords:
            continue
        fx, fy, fw, fh, frow, fcol = chip_coords[fp]
        tx, ty, tw, th, trow, tcol = chip_coords[tp]
        f_idx = p_idx_map[fp]
        t_idx = p_idx_map[tp]
        edge_attr = f'data-audit="topo-edge" data-edge="{xml_escape(fp)}->{xml_escape(tp)}"'

        if frow == trow and tcol == fcol + 1:
            # Direct adjacent right arrow
            ax0 = fx + fw + 2.0
            ax1 = tx - 3.0
            ay = fy + fh / 2.0
            parts.append(
                f'<line {edge_attr} x1="{ax0:.1f}" y1="{ay:.1f}" x2="{ax1 - 5:.1f}" y2="{ay:.1f}" '
                f'stroke="{pal["ink_muted"]}" stroke-width="1.4"/>'
            )
            parts.append(
                f'<polygon points="{ax1:.1f},{ay:.1f} {ax1 - 6:.1f},{ay - 3.6:.1f} '
                f'{ax1 - 6:.1f},{ay + 3.6:.1f}" fill="{pal["ink_muted"]}"/>'
            )
        elif frow + 1 == trow and t_idx == f_idx + 1:
            # Sequential row wrap connector kept in upper inter-row band
            mid_y = corridor_top + (9.0 if (has_row1_rework or has_cross_row_rework) else b2_row_gap / 2.0)
            sx0 = fx + fw * 0.5
            nx0 = tx + tw * 0.5
            parts.append(
                f'<path {edge_attr} d="M {sx0:.1f},{fy + fh:.1f} V {mid_y:.1f} H {nx0:.1f} V {ty - 5:.1f}" '
                f'fill="none" stroke="{pal["ink_muted"]}" stroke-width="1.2" stroke-dasharray="3,2"/>'
            )
            parts.append(
                f'<polygon points="{nx0:.1f},{ty:.1f} {nx0 - 3.5:.1f},{ty - 6:.1f} '
                f'{nx0 + 3.5:.1f},{ty - 6:.1f}" fill="{pal["ink_muted"]}"/>'
            )
        elif frow == trow:
            # Non-adjacent same-row branch/join routed cleanly below chips (never piercing cards)
            slot = bypass_slot_by_row.get(frow, 0)
            bypass_slot_by_row[frow] = slot + 1
            x_start = fx + fw * (0.62 if tcol > fcol else 0.38)
            x_end = tx + tw * (0.38 if tcol > fcol else 0.62)
            by_y = fy + fh + 11.0 + slot * 9.0
            parts.append(
                f'<path {edge_attr} d="M {x_start:.1f},{fy + fh:.1f} V {by_y:.1f} H {x_end:.1f} V {ty + th + 5:.1f}" '
                f'fill="none" stroke="{pal["ink_muted"]}" stroke-width="1.3"/>'
            )
            parts.append(
                f'<polygon points="{x_end:.1f},{ty + th:.1f} {x_end - 3.6:.1f},{ty + th + 6:.1f} '
                f'{x_end + 3.6:.1f},{ty + th + 6:.1f}" fill="{pal["ink_muted"]}"/>'
            )
        else:
            # Cross-row normal edge routed cleanly inside inter-row corridor
            mid_y = corridor_top + b2_row_gap * 0.5
            sx0 = fx + fw * 0.5
            nx0 = tx + tw * 0.5
            if frow < trow:
                parts.append(
                    f'<path {edge_attr} d="M {sx0:.1f},{fy + fh:.1f} V {mid_y:.1f} H {nx0:.1f} V {ty - 5:.1f}" '
                    f'fill="none" stroke="{pal["ink_muted"]}" stroke-width="1.3"/>'
                )
                parts.append(
                    f'<polygon points="{nx0:.1f},{ty:.1f} {nx0 - 3.6:.1f},{ty - 6:.1f} '
                    f'{nx0 + 3.6:.1f},{ty - 6:.1f}" fill="{pal["ink_muted"]}"/>'
                )
            else:
                parts.append(
                    f'<path {edge_attr} d="M {sx0:.1f},{fy:.1f} V {mid_y:.1f} H {nx0:.1f} V {ty + th + 5:.1f}" '
                    f'fill="none" stroke="{pal["ink_muted"]}" stroke-width="1.3"/>'
                )
                parts.append(
                    f'<polygon points="{nx0:.1f},{ty + th:.1f} {nx0 - 3.6:.1f},{ty + th + 6:.1f} '
                    f'{nx0 + 3.6:.1f},{ty + th + 6:.1f}" fill="{pal["ink_muted"]}"/>'
                )

    # Render dashed amber rework feedback arc(s) — P2-20 safe forward & backward cross-row routing
    cross_arc_idx = 0
    same_row_arc_idx: dict[int, int] = {0: 0, 1: 0}
    for fp, tp, alabel in prep.rework_arcs[:3]:
        if fp not in chip_coords or tp not in chip_coords:
            continue
        fx, fy, fw, fh, frow, _fcol = chip_coords[fp]
        tx, ty, tw, th, trow, _tcol = chip_coords[tp]
        x_start = fx + fw * 0.52
        x_end = tx + tw * 0.48
        rw_attr = f'data-audit="rework-arc" data-edge="{xml_escape(fp)}->{xml_escape(tp)}"'

        if frow == trow:
            slot = same_row_arc_idx.get(frow, 0)
            same_row_arc_idx[frow] = slot + 1
            top_y = min(fy, ty)
            min_arc_y = (b2_y + 30.0) if frow == 0 else (corridor_top + 16.0)
            apex_y = max(min_arc_y, top_y - 20.0 - slot * 16.0)
            parts.append(
                f'<path {rw_attr} d="M {x_start:.1f},{fy:.1f} '
                f'C {x_start:.1f},{apex_y:.1f} {x_end:.1f},{apex_y:.1f} {x_end:.1f},{ty - 5:.1f}" '
                f'fill="none" stroke="{pal["rework_accent"]}" stroke-width="1.8" '
                f'stroke-dasharray="5,3"/>'
            )
            parts.append(
                f'<polygon points="{x_end:.1f},{ty:.1f} {x_end - 4:.1f},{ty - 6.5:.1f} '
                f'{x_end + 4:.1f},{ty - 6.5:.1f}" fill="{pal["rework_accent"]}"/>'
            )
            lbl_fit = truncate_text(f"↺ {alabel}", max(80.0, abs(x_end - x_start) + 40.0), 9.5)
            pill_w = measure_text_px(lbl_fit, 9.5) + 14.0
            pill_h = 16.0
            mid_x = (x_start + x_end) / 2.0 - pill_w / 2.0
            mid_x = min(max(b2_x + 16.0, mid_x), b2_x + b2_w - 16.0 - pill_w)
            pill_y = max(min_arc_y - 2.0, apex_y - 4.0)
            if not audit.check_overlap("rework_pills", mid_x, pill_y, mid_x + pill_w, pill_y + pill_h):
                audit.record_box("rework_pills", mid_x, pill_y, mid_x + pill_w, pill_y + pill_h)
                parts.append(
                    f'<rect x="{mid_x:.1f}" y="{pill_y:.1f}" width="{pill_w:.1f}" height="{pill_h:.1f}" rx="8" '
                    f'fill="{pal["rework_bg"]}" stroke="{pal["rework_border"]}" stroke-width="0.9"/>'
                )
                audit.record_text(
                    mid_x + pill_w / 2.0,
                    pill_y + 11.5,
                    lbl_fit,
                    9.5,
                    anchor="middle",
                    box=(mid_x, pill_y, mid_x + pill_w, pill_y + pill_h),
                )
                parts.append(
                    f'<text x="{mid_x + pill_w / 2.0:.1f}" y="{pill_y + 11.5:.1f}" '
                    f'text-anchor="middle" font-family="{sans_esc}" '
                    f'font-size="9.5" font-weight="600" fill="{pal["rework_accent"]}">'
                    f"{xml_escape(lbl_fit)}</text>"
                )
        else:
            # Cross-row rework: stay strictly in inter-row corridor (never pierce any chip!)
            corridor_y = corridor_top + 22.0 + cross_arc_idx * 9.0
            corridor_y = min(corridor_y, corridor_bot - 10.0)
            cross_arc_idx += 1
            if frow < trow:
                # Top row -> Bottom row: exit bottom edge of source, enter top edge of target
                parts.append(
                    f'<path {rw_attr} d="M {x_start:.1f},{fy + fh:.1f} '
                    f'V {corridor_y:.1f} H {x_end:.1f} V {ty - 5:.1f}" '
                    f'fill="none" stroke="{pal["rework_accent"]}" stroke-width="1.8" '
                    f'stroke-dasharray="5,3"/>'
                )
                parts.append(
                    f'<polygon points="{x_end:.1f},{ty:.1f} {x_end - 4:.1f},{ty - 6.5:.1f} '
                    f'{x_end + 4:.1f},{ty - 6.5:.1f}" fill="{pal["rework_accent"]}"/>'
                )
            else:
                # Bottom row -> Top row: exit TOP edge of source, enter BOTTOM edge of target
                parts.append(
                    f'<path {rw_attr} d="M {x_start:.1f},{fy:.1f} '
                    f'V {corridor_y:.1f} H {x_end:.1f} V {ty + th + 5:.1f}" '
                    f'fill="none" stroke="{pal["rework_accent"]}" stroke-width="1.8" '
                    f'stroke-dasharray="5,3"/>'
                )
                parts.append(
                    f'<polygon points="{x_end:.1f},{ty + th:.1f} {x_end - 4:.1f},{ty + th + 6.5:.1f} '
                    f'{x_end + 4:.1f},{ty + th + 6.5:.1f}" fill="{pal["rework_accent"]}"/>'
                )

    cur_y += band2_h + band_gap

    # =========================================================================
    # BAND 3: True-Scale Swimlane Gantt + Quality Overlay
    # =========================================================================
    b3_x, b3_y, b3_w, b3_h = margin_x, cur_y, inner_w, band3_h
    audit.record_box("bands", b3_x, b3_y, b3_x + b3_w, b3_y + b3_h)
    parts.append(
        f'<rect x="{b3_x}" y="{b3_y}" width="{b3_w}" height="{b3_h}" rx="10" '
        f'fill="{pal["card_bg"]}" stroke="{pal["card_border"]}" stroke-width="1"/>'
    )

    time_axis_y = b3_y + 24
    phase_strip_y = b3_y + 28
    rows_y0 = b3_y + b3_header_h
    rows_h = sum(b3_sep_h if kind == "sep" else lane_h for kind, _ in b3_rows)
    rows_y1 = rows_y0 + rows_h

    break_rects = mapper.break_rects()

    rail_hdr = truncate_text("角色 / harness:model@effort", rail_w - 22, 10.5)
    audit.record_text(
        b3_x + 14,
        phase_strip_y + phase_strip_total_h / 2.0 + 4.0,
        rail_hdr,
        10.5,
        box=(b3_x + 10, b3_y + 8, plot_x0 - 4, rows_y0),
    )
    parts.append(
        f'<text x="{b3_x + 14}" y="{phase_strip_y + phase_strip_total_h / 2.0 + 4.0:.1f}" '
        f'font-family="{sans_esc}" font-size="10.5" font-weight="700" '
        f'fill="{pal["ink_secondary"]}">{xml_escape(rail_hdr)}</text>'
    )

    # Synced phase background column bands + multi-track overlap-safe phase header strip
    tint_opacity = "0.45" if prep.phases_overlap else "0.72"
    for ph in prep.phases:
        px0 = mapper.to_x(ph.start_s)
        px1 = max(px0 + 1.0, mapper.to_x(ph.end_s))
        pw = px1 - px0
        cat_pal = pal["categories"][ph.category]
        parts.append(
            f'<rect x="{px0:.1f}" y="{rows_y0}" width="{pw:.1f}" height="{rows_h}" '
            f'fill="{cat_pal["band_tint"]}" fill-opacity="{tint_opacity}"/>'
        )

        tr_idx = phase_tracks.get(ph.id, 0)
        py0 = phase_strip_y + tr_idx * phase_track_h
        audit.record_box("phase_headers", px0, py0, px1, py0 + phase_track_h, pad=0.6)
        parts.append(
            f'<rect data-audit="phase-header" x="{px0:.1f}" y="{py0:.1f}" '
            f'width="{pw:.1f}" height="{phase_track_h}" '
            f'fill="{cat_pal["soft"]}" stroke="{pal["card_bg"]}" stroke-width="1"/>'
        )
        top_stripe_col = (
            pal["rework_accent"]
            if (ph.topology == "rework" or ph.rework_from_phase)
            else cat_pal["solid"]
        )
        parts.append(
            f'<rect x="{px0:.1f}" y="{py0:.1f}" width="{pw:.1f}" height="2.5" fill="{top_stripe_col}"/>'
        )

        full_ph_lbl = f"{circled_num(ph.index)} {ph.label}"
        short_ph_lbl = circled_num(ph.index)
        chosen_lbl = ""
        if pw >= measure_text_px(full_ph_lbl, 9.5) + 10:
            chosen_lbl = full_ph_lbl
        elif pw >= measure_text_px(short_ph_lbl, 9.5) + 4:
            chosen_lbl = short_ph_lbl
        if chosen_lbl:
            lbl_y = py0 + phase_track_h * 0.68
            audit.record_text(
                px0 + pw / 2.0,
                lbl_y,
                chosen_lbl,
                9.5,
                anchor="middle",
                box=(px0, py0, px1, py0 + phase_track_h),
            )
            parts.append(
                f'<text x="{px0 + pw / 2.0:.1f}" y="{lbl_y:.1f}" '
                f'text-anchor="middle" font-family="{sans_esc}" '
                f'font-size="9.5" font-weight="600" fill="{cat_pal["text_on_soft"]}">'
                f"{xml_escape(chosen_lbl)}</text>"
            )

    # Time axis ticks & vertical hairlines (displayed in local/preserved timezone)
    step_s = _choose_tick_step(mapper.active_s, target_ticks=7)
    tick_times: list[float] = [0.0]
    t_cur = step_s
    while t_cur < prep.timeline_end_s - step_s * 0.25:
        tick_times.append(t_cur)
        t_cur += step_s
    tick_times.append(prep.timeline_end_s)

    last_tick_right = -1e9
    for t_val in tick_times:
        if any(b.start_s < t_val < b.end_s for b in prep.axis_breaks):
            continue
        tx = mapper.to_x(t_val)
        tlbl = _format_tick_label(t_val, prep.started_display_dt, prep.timeline_end_s, step_s)
        tw = measure_text_px(tlbl, 9.5, mono=True)
        if abs(tx - plot_x0) < 2:
            anchor = "start"
            lx0, lx1 = tx, tx + tw
        elif abs(tx - plot_x1) < 2:
            anchor = "end"
            lx0, lx1 = tx - tw, tx
        else:
            anchor = "middle"
            lx0, lx1 = tx - tw / 2.0, tx + tw / 2.0
            if lx0 < plot_x0:
                anchor = "start"
                lx0, lx1 = tx, tx + tw
            elif lx1 > plot_x1:
                anchor = "end"
                lx0, lx1 = tx - tw, tx
        near_break = any((lx1 > bx0 - 4 and lx0 < bx1 + 4) for bx0, bx1, _ in break_rects)
        if lx0 < last_tick_right + 10 or near_break:
            continue
        last_tick_right = lx1
        audit.record_text(
            tx,
            time_axis_y - 4,
            tlbl,
            9.5,
            mono=True,
            anchor=anchor,
            box=(plot_x0 - 2, b3_y + 4, plot_x1 + 2, time_axis_y + 2),
        )
        parts.append(
            f'<text x="{tx:.1f}" y="{time_axis_y - 4}" text-anchor="{anchor}" '
            f'font-family="{mono_esc}" font-size="9.5" '
            f'fill="{pal["ink_muted"]}">{xml_escape(tlbl)}</text>'
        )
        parts.append(
            f'<line x1="{tx:.1f}" y1="{phase_strip_y + phase_strip_total_h}" '
            f'x2="{tx:.1f}" y2="{rows_y1}" stroke="{pal["grid_line"]}" '
            f'stroke-width="0.8" stroke-dasharray="2,3"/>'
        )

    parts.append(
        f'<line x1="{plot_x0:.1f}" y1="{phase_strip_y}" x2="{plot_x0:.1f}" y2="{rows_y1}" '
        f'stroke="{pal["divider"]}" stroke-width="1"/>'
    )

    row_y_cursor = float(rows_y0)
    lane_y_map: dict[str, float] = {}
    for kind, payload in b3_rows:
        if kind == "sep":
            row_y_cursor += b3_sep_h
        else:
            lane_y_map[payload.lane_key] = row_y_cursor
            row_y_cursor += lane_h

    for ph in prep.phases:
        if ph.topology in ("fanout", "swarm"):
            group_ys = [
                lane_y_map[ln.lane_key] + lane_h / 2.0
                for ln in prep.lanes
                if ln.group_phase_id == ph.id and ln.lane_key in lane_y_map
            ]
            if len(group_ys) >= 2:
                gx = mapper.to_x(ph.start_s)
                parts.append(
                    f'<line x1="{gx:.1f}" y1="{min(group_ys):.1f}" '
                    f'x2="{gx:.1f}" y2="{max(group_ys):.1f}" '
                    f'stroke="{pal["categories"][ph.category]["solid"]}" '
                    f'stroke-width="1.3" stroke-opacity="0.38"/>'
                )

    # Render swimlanes & strictly non-overlapping bars (P1-27)
    row_y = float(rows_y0)
    lane_visual_idx = 0
    for kind, payload in b3_rows:
        if kind == "sep":
            g_title, g_cat = payload
            parts.append(
                f'<rect x="{b3_x + 1}" y="{row_y:.1f}" width="{b3_w - 2}" height="{b3_sep_h}" '
                f'fill="{pal["group_sep_bg"]}"/>'
            )
            parts.append(
                f'<rect x="{b3_x + 1}" y="{row_y:.1f}" width="3" height="{b3_sep_h}" '
                f'fill="{pal["categories"][g_cat]["solid"]}"/>'
            )
            gt_fit = truncate_text(g_title, rail_w - 24, 10.0)
            audit.record_text(
                b3_x + 14,
                row_y + 13.5,
                gt_fit,
                10.0,
                box=(b3_x + 8, row_y, plot_x0 - 4, row_y + b3_sep_h),
            )
            parts.append(
                f'<text x="{b3_x + 14}" y="{row_y + 13.5:.1f}" font-family="{sans_esc}" '
                f'font-size="10" font-weight="700" fill="{pal["ink_secondary"]}">'
                f"{xml_escape(gt_fit)}</text>"
            )
            row_y += b3_sep_h
            continue

        ln: _LaneItem = payload
        if lane_visual_idx % 2 == 1:
            parts.append(
                f'<rect x="{b3_x + 1}" y="{row_y:.1f}" width="{rail_w - 1}" height="{lane_h}" '
                f'fill="{pal["lane_alt_bg"]}" fill-opacity="0.65"/>'
            )
        parts.append(
            f'<line x1="{b3_x + 8}" y1="{row_y + lane_h:.1f}" x2="{plot_x1:.1f}" y2="{row_y + lane_h:.1f}" '
            f'stroke="{pal["grid_line"]}" stroke-width="0.7"/>'
        )
        lane_visual_idx += 1

        mid_y = row_y + lane_h / 2.0
        role_fit = truncate_text(ln.role_label, role_col_w, 10.5)
        role_fw = "700" if ln.is_coordinator else "600"
        role_fill = pal["ink_primary"] if not ln.is_folded else pal["ink_muted"]
        audit.record_text(
            b3_x + 14,
            mid_y + 3.8,
            role_fit,
            10.5,
            box=(b3_x + 10, row_y + 1, b3_x + 14 + role_col_w + 2, row_y + lane_h - 1),
        )
        parts.append(
            f'<text x="{b3_x + 14}" y="{mid_y + 3.8:.1f}" font-family="{sans_esc}" '
            f'font-size="10.5" font-weight="{role_fw}" fill="{role_fill}">'
            f"{xml_escape(role_fit)}</text>"
        )

        pill_h = min(19.0, lane_h - 6.0)
        pill_y = mid_y - pill_h / 2.0
        model_fit = truncate_model_key(ln.model_key, pill_col_w - 10.0, 9.5)
        actual_pill_w = min(
            pill_col_w,
            max(42.0, measure_text_px(model_fit, 9.5, mono=True) + 10.0),
        )
        pill_x = plot_x0 - 10.0 - actual_pill_w
        # P1-05: Precompute optional attribute outside f-string (Python 3.9+ clean).
        folded_dash_attr = ' stroke-dasharray="3,2"' if ln.is_folded else ""
        parts.append(
            f'<rect x="{pill_x:.1f}" y="{pill_y:.1f}" width="{actual_pill_w:.1f}" '
            f'height="{pill_h:.1f}" rx="4" fill="{pal["mono_pill_bg"]}" '
            f'stroke="{pal["mono_pill_border"]}" stroke-width="0.8"{folded_dash_attr}/>'
        )
        audit.record_text(
            pill_x + 5,
            mid_y + 3.4,
            model_fit,
            9.5,
            mono=True,
            box=(pill_x, pill_y - 1, pill_x + actual_pill_w, pill_y + pill_h + 1),
        )
        parts.append(
            f'<text x="{pill_x + 5:.1f}" y="{mid_y + 3.4:.1f}" font-family="{mono_esc}" '
            f'font-size="9.5" fill="{pal["mono_pill_ink"]}">{xml_escape(model_fit)}</text>'
        )

        # Layout strictly non-overlapping bar rects for all spans on this lane
        bar_rects = _layout_lane_bars(ln.spans, mapper, plot_x0, plot_x1, row_y, lane_h)
        lane_esc = xml_escape(ln.lane_key)
        lane_geom_layer = f"lane_geom:{ln.lane_key}"
        lane_bars_layer = f"lane_bars:{ln.lane_key}"

        # Register ALL bar rects upfront so subsequent outside labels can never collide with ANY bar
        for bx0, by0, bx1, by1 in bar_rects:
            audit.record_box(lane_bars_layer, bx0, by0, bx1, by1)
            audit.record_box(lane_geom_layer, bx0, by0, bx1, by1)

        for sp_i, sp in enumerate(ln.spans):
            bx0, by0, bx1, by1 = bar_rects[sp_i]
            bw = max(1.0, bx1 - bx0)
            bh = max(4.0, by1 - by0)
            bar_mid_y = (by0 + by1) / 2.0
            cat_pal = pal["categories"][sp.category]
            rx_val = "4" if bw >= 5.0 else "1"

            if ln.is_folded:
                parts.append(
                    f'<rect data-audit="gantt-bar" data-lane="{lane_esc}" '
                    f'x="{bx0:.1f}" y="{by0:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="{rx_val}" '
                    f'fill="{cat_pal["soft"]}" fill-opacity="0.72" stroke="{cat_pal["soft_border"]}" '
                    f'stroke-width="1" stroke-dasharray="4,2"/>'
                )
            elif sp.is_critical:
                parts.append(
                    f'<rect data-audit="gantt-bar" data-lane="{lane_esc}" '
                    f'x="{bx0:.1f}" y="{by0:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="{rx_val}" '
                    f'fill="{cat_pal["solid"]}"/>'
                )
                if bw >= 5.0:
                    cap_w = min(3.5, bw)
                    parts.append(
                        f'<path d="{_left_rounded_cap_path(bx0, by0, cap_w, bh, 4)}" '
                        f'fill="{cat_pal["cap"]}"/>'
                    )
            else:
                parts.append(
                    f'<rect data-audit="gantt-bar" data-lane="{lane_esc}" '
                    f'x="{bx0:.1f}" y="{by0:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="{rx_val}" '
                    f'fill="{cat_pal["soft"]}" stroke="{cat_pal["soft_border"]}" stroke-width="1"/>'
                )

            # P2-19: Draw wait hatch ONLY for explicitly evidenced wait_intervals (never guess!)
            if sp.wait_intervals and not ln.is_folded and bw >= 6.0:
                for w0, w1 in sp.wait_intervals:
                    wx0 = max(bx0 + 1.0, mapper.to_x(w0))
                    wx1 = min(bx1 - 1.0, mapper.to_x(w1))
                    if wx1 - wx0 >= 4.0:
                        parts.append(
                            f'<rect x="{wx0:.1f}" y="{by0 + 1:.1f}" '
                            f'width="{wx1 - wx0:.1f}" height="{bh - 2:.1f}" rx="2" '
                            f'fill="url(#hatch-wait)"/>'
                        )

            # P1-19: Draw straggler tail hatch ONLY from real tail_over_median_s > 0
            if sp.is_straggler and sp.straggler_tail_s > 0.0 and not ln.is_folded and bw >= 6.0:
                tail_x0 = max(bx0 + 2.0, mapper.to_x(sp.end_s - sp.straggler_tail_s))
                tail_w = bx1 - tail_x0
                if tail_w >= 3.0 and tail_x0 < bx1:
                    parts.append(
                        f'<rect x="{tail_x0:.1f}" y="{by0:.1f}" width="{tail_w:.1f}" '
                        f'height="{bh:.1f}" rx="3" fill="url(#hatch-straggler)" '
                        f'stroke="{pal["rework_accent"]}" stroke-width="0.9"/>'
                    )

            # Duration + up to 2 micro-badges (3-level zero-overflow placement)
            dur_txt = (
                f"×{ln.folded_count} 节点"
                if ln.is_folded
                else schema.format_duration(sp.duration_s)
            )
            dur_w = measure_text_px(dur_txt, 10.0, mono=True)

            badge_items: list[tuple[str, str, float]] = []
            for bkind, btxt in sp.badges[:2]:
                glyph = BADGE_GLYPH.get(bkind, "•")
                b_label = truncate_text(f"{glyph} {btxt}", 118.0, 9.5)
                b_w = measure_text_px(b_label, 9.5) + 10.0
                badge_items.append((bkind, b_label, b_w))
            if (
                sp.is_straggler
                and sp.straggler_tail_s > 0.0
                and len(badge_items) < 2
                and not ln.is_folded
            ):
                s_lbl = "▲ 长尾"
                badge_items.append(("straggler", s_lbl, measure_text_px(s_lbl, 9.5) + 10.0))

            badge_gap = 5.0

            def _block_width(items: list[tuple[str, str, float]]) -> float:
                if not items:
                    return dur_w
                return dur_w + sum(it[2] + badge_gap for it in items)

            prev_bound = plot_x0 + 4.0
            next_bound = plot_x1 - 2.0
            for other_i, (ox0, oy0, ox1, oy1) in enumerate(bar_rects):
                if other_i == sp_i:
                    continue
                if oy1 <= by0 or oy0 >= by1:
                    continue
                if ox1 <= bx0 + 0.5:
                    prev_bound = max(prev_bound, ox1 + 5.0)
                if ox0 >= bx1 - 0.5:
                    next_bound = min(next_bound, ox0 - 5.0)

            for br_x0, br_x1, _ in break_rects:
                if br_x0 >= bx1 - 1.0:
                    next_bound = min(next_bound, br_x0 - 4.0)
                if br_x1 <= bx0 + 1.0:
                    prev_bound = max(prev_bound, br_x1 + 4.0)

            right_avail = max(0.0, next_bound - (bx1 + 6.0))
            left_avail = max(0.0, (bx0 - 6.0) - prev_bound)
            lbl_y0 = by0
            lbl_y1 = by1

            placed_mode: str | None = None
            placed_badges: list[tuple[str, str, float]] = []
            block_x = 0.0

            candidate_sets: list[list[tuple[str, str, float]]] = [badge_items]
            if len(badge_items) > 1:
                candidate_sets.append(badge_items[:1])
            if badge_items:
                candidate_sets.append([])

            for cand in candidate_sets:
                bw_needed = _block_width(cand)
                # Level 1: Right of bar
                if bw_needed <= right_avail:
                    cand_x = bx1 + 6.0
                    if not audit.check_overlap(
                        lane_geom_layer, cand_x, lbl_y0, cand_x + bw_needed, lbl_y1
                    ):
                        placed_mode = "right"
                        placed_badges = cand
                        block_x = cand_x
                        break
                # Level 2: Inside bar (only if height fits cleanly)
                if not cand and bw >= dur_w + 10.0 and bh >= 14.0:
                    cand_x = bx0 + (bw - dur_w) / 2.0
                    placed_mode = "inside"
                    placed_badges = []
                    block_x = cand_x
                    break
                if cand and bw >= bw_needed + 14.0 and bh >= 18.0:
                    cand_x = bx1 - 6.0 - bw_needed
                    if cand_x >= bx0 + 6.0:
                        placed_mode = "inside"
                        placed_badges = cand
                        block_x = cand_x
                        break
                # Level 3: Left of bar
                if bw_needed <= left_avail:
                    cand_x = bx0 - 6.0 - bw_needed
                    if not audit.check_overlap(
                        lane_geom_layer, cand_x, lbl_y0, cand_x + bw_needed, lbl_y1
                    ):
                        placed_mode = "left"
                        placed_badges = cand
                        block_x = cand_x
                        break

            if placed_mode is not None:
                dur_fw = "700" if sp.is_critical else "500"
                if placed_mode == "inside":
                    dur_fill = (
                        pal["ink_on_solid"]
                        if (sp.is_critical and not ln.is_folded)
                        else cat_pal["text_on_soft"]
                    )
                    dur_box = (bx0 + 1.0, by0, bx1 - 1.0, by1)
                    audit_target_layer = f"inside:{ln.lane_key}:{sp_i}"
                else:
                    dur_fill = pal["ink_primary"] if sp.is_critical else pal["ink_secondary"]
                    dur_box = (plot_x0, row_y, plot_x1, row_y + lane_h)
                    audit_target_layer = lane_geom_layer

                dur_bbox = audit.record_text(
                    block_x,
                    bar_mid_y + 3.5,
                    dur_txt,
                    10.0,
                    mono=True,
                    box=dur_box,
                )
                audit.record_box(
                    audit_target_layer,
                    dur_bbox[0],
                    max(lbl_y0, dur_bbox[1]),
                    dur_bbox[2],
                    min(lbl_y1, dur_bbox[3]),
                )
                parts.append(
                    f'<text data-audit="bar-label" data-lane="{lane_esc}" '
                    f'data-placement="{placed_mode}" '
                    f'x="{block_x:.1f}" y="{bar_mid_y + 3.5:.1f}" '
                    f'font-family="{mono_esc}" font-size="10" '
                    f'font-weight="{dur_fw}" fill="{dur_fill}">'
                    f"{xml_escape(dur_txt)}</text>"
                )

                bx_cur = block_x + dur_w + badge_gap
                badge_h = min(17.0, bh)
                badge_y = bar_mid_y - badge_h / 2.0
                for bkind, blbl, b_w in placed_badges:
                    bpal = pal["badges"].get(bkind, pal["badges"]["speed"])
                    audit.record_box(
                        audit_target_layer,
                        bx_cur,
                        badge_y,
                        bx_cur + b_w,
                        badge_y + badge_h,
                    )
                    parts.append(
                        f'<rect data-audit="bar-badge" data-lane="{lane_esc}" '
                        f'data-placement="{placed_mode}" '
                        f'x="{bx_cur:.1f}" y="{badge_y:.1f}" width="{b_w:.1f}" '
                        f'height="{badge_h:.1f}" rx="4" fill="{bpal["bg"]}" '
                        f'stroke="{bpal["border"]}" stroke-width="0.8"/>'
                    )
                    audit.record_text(
                        bx_cur + b_w / 2.0,
                        bar_mid_y + 3.2,
                        blbl,
                        9.5,
                        anchor="middle",
                        box=(bx_cur, badge_y - 1.0, bx_cur + b_w, badge_y + badge_h + 1.0),
                    )
                    parts.append(
                        f'<text x="{bx_cur + b_w / 2.0:.1f}" y="{bar_mid_y + 3.2:.1f}" '
                        f'text-anchor="middle" font-family="{sans_esc}" '
                        f'font-size="9.5" font-weight="600" fill="{bpal["fg"]}">'
                        f"{xml_escape(blbl)}</text>"
                    )
                    bx_cur += b_w + badge_gap

        row_y += lane_h

    # Render Long-Pause Axis Break columns OVER the plot grid
    for bx0, bx1, brk in break_rects:
        bw = bx1 - bx0
        parts.append(
            f'<rect x="{bx0:.1f}" y="{phase_strip_y}" width="{bw:.1f}" '
            f'height="{rows_y1 - phase_strip_y}" fill="{pal["axis_break_bg"]}" fill-opacity="0.92"/>'
        )
        parts.append(
            f'<line x1="{bx0:.1f}" y1="{phase_strip_y}" x2="{bx0:.1f}" y2="{rows_y1}" '
            f'stroke="{pal["axis_break_stroke"]}" stroke-width="1.3" stroke-dasharray="4,3"/>'
        )
        parts.append(
            f'<line x1="{bx1:.1f}" y1="{phase_strip_y}" x2="{bx1:.1f}" y2="{rows_y1}" '
            f'stroke="{pal["axis_break_stroke"]}" stroke-width="1.3" stroke-dasharray="4,3"/>'
        )
        brk_lbl = truncate_text(brk.label, bw - 6, 9.5, mono=True)
        brk_y = phase_strip_y + phase_strip_total_h / 2.0 + 3.5
        audit.record_text(
            bx0 + bw / 2.0,
            brk_y,
            brk_lbl,
            9.5,
            mono=True,
            anchor="middle",
            box=(bx0, phase_strip_y, bx1, phase_strip_y + phase_strip_total_h),
        )
        parts.append(
            f'<text x="{bx0 + bw / 2.0:.1f}" y="{brk_y:.1f}" text-anchor="middle" '
            f'font-family="{mono_esc}" font-size="9.5" font-weight="700" '
            f'fill="{pal["axis_break_stroke"]}">{xml_escape(brk_lbl)}</text>'
        )

    # Bottom Legend Row inside Band 3
    leg_y = rows_y1 + 19
    leg_x = float(b3_x + 14)
    leg_max_x = float(b3_x + b3_w - 16)
    legend_entries: list[tuple[str, str]] = [
        ("solid", "关键路径"),
        ("soft", "并行非关键"),
        ("hatch", "长尾溢出"),
        ("rework", "审查返工"),
        ("adopt", "★ 采纳"),
        ("bug", "✓ 命中"),
        ("flaw", "! 风险"),
        ("speed", "⚡ 速度"),
    ]
    for ltype, ltext in legend_entries:
        tw = measure_text_px(ltext, 9.5)
        swatch_w = 14.0 if ltype in ("solid", "soft", "hatch", "rework") else 0.0
        item_w = swatch_w + tw + 16.0
        if leg_x + item_w > leg_max_x:
            break
        if ltype == "solid":
            parts.append(
                f'<rect x="{leg_x:.1f}" y="{leg_y - 8:.1f}" width="11" height="9" rx="2" '
                f'fill="{pal["categories"]["build"]["solid"]}"/>'
            )
            parts.append(
                f'<rect x="{leg_x:.1f}" y="{leg_y - 8:.1f}" width="2.5" height="9" rx="1" '
                f'fill="{pal["categories"]["build"]["cap"]}"/>'
            )
        elif ltype == "soft":
            parts.append(
                f'<rect x="{leg_x:.1f}" y="{leg_y - 8:.1f}" width="11" height="9" rx="2" '
                f'fill="{pal["categories"]["build"]["soft"]}" '
                f'stroke="{pal["categories"]["build"]["soft_border"]}" stroke-width="0.8"/>'
            )
        elif ltype == "hatch":
            parts.append(
                f'<rect x="{leg_x:.1f}" y="{leg_y - 8:.1f}" width="11" height="9" rx="2" '
                f'fill="url(#hatch-straggler)" stroke="{pal["rework_accent"]}" stroke-width="0.8"/>'
            )
        elif ltype == "rework":
            parts.append(
                f'<line x1="{leg_x:.1f}" y1="{leg_y - 3.5:.1f}" x2="{leg_x + 11:.1f}" y2="{leg_y - 3.5:.1f}" '
                f'stroke="{pal["rework_accent"]}" stroke-width="1.8" stroke-dasharray="3,2"/>'
            )
        tx = leg_x + swatch_w
        fill_col = pal["badges"][ltype]["fg"] if ltype in pal["badges"] else pal["ink_muted"]
        audit.record_text(
            tx,
            leg_y,
            ltext,
            9.5,
            box=(b3_x + 8, rows_y1, leg_max_x + 4, b3_y + b3_h),
        )
        parts.append(
            f'<text x="{tx:.1f}" y="{leg_y}" font-family="{sans_esc}" '
            f'font-size="9.5" fill="{fill_col}">{xml_escape(ltext)}</text>'
        )
        leg_x += item_w

    cur_y += band3_h + band_gap

    # =========================================================================
    # BAND 4: Footer Dual-Card Summary
    # =========================================================================
    b4_y = cur_y
    lc_x, lc_w = margin_x, left_card_w
    rc_x, rc_w = margin_x + left_card_w + 14, right_card_w

    audit.record_box("bands", lc_x, b4_y, lc_x + lc_w, b4_y + band4_h)
    audit.record_box("bands", rc_x, b4_y, rc_x + rc_w, b4_y + band4_h)

    parts.append(
        f'<rect x="{lc_x}" y="{b4_y}" width="{lc_w}" height="{band4_h}" rx="10" '
        f'fill="{pal["card_bg"]}" stroke="{pal["card_border"]}" stroke-width="1"/>'
    )
    lc_title = "耗时结构与算力杠杆"
    audit.record_text(
        lc_x + 14,
        b4_y + 22,
        lc_title,
        11.5,
        box=(lc_x + 10, b4_y + 6, lc_x + lc_w - 10, b4_y + 30),
    )
    parts.append(
        f'<text x="{lc_x + 14}" y="{b4_y + 22}" font-family="{sans_esc}" '
        f'font-size="11.5" font-weight="700" fill="{pal["ink_primary"]}">{lc_title}</text>'
    )

    sbar_x = float(lc_x + 14)
    sbar_y = float(b4_y + 33)
    sbar_w = float(lc_w - 28)
    sbar_h = 22.0
    parts.append(
        f'<rect x="{sbar_x:.1f}" y="{sbar_y:.1f}" width="{sbar_w:.1f}" height="{sbar_h:.1f}" rx="5" '
        f'fill="{pal["pill_bg"]}"/>'
    )

    sx = sbar_x
    for idx_s, (cat, _val, pct) in enumerate(prep.category_shares):
        is_last = idx_s == len(prep.category_shares) - 1
        sw = (sbar_x + sbar_w - sx) if is_last else sbar_w * (pct / 100.0)
        if sw <= 0.1:
            continue
        cfill = pal["categories"][cat]["solid"]
        rx_attr = ' rx="3"' if len(prep.category_shares) == 1 else ""
        parts.append(
            f'<rect x="{sx:.1f}" y="{sbar_y:.1f}" width="{sw:.1f}" height="{sbar_h:.1f}"{rx_attr} '
            f'fill="{cfill}"/>'
        )
        pct_lbl = f"{pct:.0f}%"
        if sw >= measure_text_px(pct_lbl, 9.5, mono=True) + 8.0:
            audit.record_text(
                sx + sw / 2.0,
                sbar_y + 14.5,
                pct_lbl,
                9.5,
                mono=True,
                anchor="middle",
                box=(sx, sbar_y, sx + sw, sbar_y + sbar_h),
            )
            parts.append(
                f'<text x="{sx + sw / 2.0:.1f}" y="{sbar_y + 14.5:.1f}" text-anchor="middle" '
                f'font-family="{mono_esc}" font-size="9.5" font-weight="700" '
                f'fill="{pal["ink_on_solid"]}">{pct_lbl}</text>'
            )
        sx += sw

    ly = sbar_y + sbar_h + 18
    for lrow in legend_rows:
        lx = float(lc_x + 14)
        for cat, lbl, item_w in lrow:
            parts.append(
                f'<rect x="{lx:.1f}" y="{ly - 8:.1f}" width="8" height="8" rx="2" '
                f'fill="{pal["categories"][cat]["solid"]}"/>'
            )
            audit.record_text(
                lx + 12,
                ly,
                lbl,
                10.0,
                box=(lc_x + 10, sbar_y + sbar_h, lc_x + lc_w - 10, b4_y + band4_h),
            )
            parts.append(
                f'<text x="{lx + 12:.1f}" y="{ly}" font-family="{sans_esc}" '
                f'font-size="10" fill="{pal["ink_secondary"]}">{xml_escape(lbl)}</text>'
            )
            lx += item_w
        ly += 16

    cy_cap = ly + 4
    for cap_ln in caption_lines:
        audit.record_text(
            lc_x + 14,
            cy_cap,
            cap_ln,
            10.5,
            box=(lc_x + 10, sbar_y + sbar_h, lc_x + lc_w - 10, b4_y + band4_h - 4),
        )
        parts.append(
            f'<text x="{lc_x + 14}" y="{cy_cap}" font-family="{sans_esc}" '
            f'font-size="10.5" fill="{pal["ink_muted"]}">{xml_escape(cap_ln)}</text>'
        )
        cy_cap += 15

    parts.append(
        f'<rect x="{rc_x}" y="{b4_y}" width="{rc_w}" height="{band4_h}" rx="10" '
        f'fill="{pal["card_bg"]}" stroke="{pal["card_border"]}" stroke-width="1"/>'
    )
    rc_title = "复盘洞察与关键结论"
    audit.record_text(
        rc_x + 14,
        b4_y + 22,
        rc_title,
        11.5,
        box=(rc_x + 10, b4_y + 6, rc_x + rc_w - 10, b4_y + 30),
    )
    parts.append(
        f'<text x="{rc_x + 14}" y="{b4_y + 22}" font-family="{sans_esc}" '
        f'font-size="11.5" font-weight="700" fill="{pal["ink_primary"]}">{rc_title}</text>'
    )

    bullet_colors = (
        pal["categories"]["think"]["solid"],
        pal["categories"]["build"]["solid"],
        pal["rework_accent"],
    )
    ty_cur = b4_y + 42
    for b_idx, (_lbl, blines) in enumerate(wrapped_takeaways):
        bcol = bullet_colors[b_idx % len(bullet_colors)]
        parts.append(
            f'<circle cx="{rc_x + 18}" cy="{ty_cur - 4}" r="3.2" fill="{bcol}"/>'
        )
        for line in blines:
            audit.record_text(
                rc_x + 28,
                ty_cur,
                line,
                11.0,
                box=(rc_x + 24, b4_y + 26, rc_x + rc_w - 10, b4_y + band4_h - 4),
            )
            parts.append(
                f'<text x="{rc_x + 28}" y="{ty_cur}" font-family="{sans_esc}" '
                f'font-size="11" fill="{pal["ink_primary"]}">{xml_escape(line)}</text>'
            )
            ty_cur += 16
        ty_cur += 5

    parts.append("</svg>")
    svg_text = "\n".join(parts) + "\n"

    # P2-21: Parse XML & inspect ONLY style/presentation attributes for CSS var(--
    svg_valid_xml = True
    no_css_vars = True
    try:
        svg_root = ET.fromstring(svg_text)
        no_css_vars = not _has_css_var_in_svg_tree(svg_root)
    except ET.ParseError:
        svg_valid_xml = False
        no_css_vars = False

    if prep.density_mode == "dense" and canvas_h > 1500:
        audit.overflow_warnings += 1

    geometry = {
        "svg_valid_xml": svg_valid_xml,
        "no_css_vars": no_css_vars,
        "clipped_labels": audit.clipped_labels,
        "overlapping_boxes": audit.overlapping_boxes,
        "overflow_warnings": audit.overflow_warnings,
        "width": canvas_w,
        "height": canvas_h,
        "density_mode": prep.density_mode,
    }
    return svg_text, geometry


# ---------------------------------------------------------------------------
# Safe Cross-Platform Rasterizer Chain (rsvg -> resvg -> chrome -> inkscape)
# ---------------------------------------------------------------------------


def _find_headless_chrome() -> str | None:
    """Locate headless Chromium binary safely across macOS / Linux / Playwright cache."""
    direct = shutil.which("chrome-headless-shell")
    if direct:
        return direct

    home = Path.home()
    cache_roots = [
        home / "Library" / "Caches" / "ms-playwright",
        home / ".cache" / "ms-playwright",
    ]
    found: list[Path] = []
    for root in cache_roots:
        if not root.is_dir():
            continue
        for cand in root.glob("chromium_headless_shell-*/chrome-*/chrome-headless-shell"):
            if cand.is_file() and os.access(cand, os.X_OK):
                found.append(cand)
    if found:
        found.sort(reverse=True)
        return str(found[0])

    for name in ("chromium", "chromium-browser", "google-chrome"):
        exe = shutil.which(name)
        if exe:
            return exe
    return None


def _is_valid_png(
    path: Path,
    *,
    expected_w: int | None = None,
    expected_h: int | None = None,
) -> bool:
    """Validate real PNG structure (signature, chunk CRCs, IHDR 2x dimensions, IDAT, IEND)."""
    try:
        if not path.is_file():
            return False
        data = path.read_bytes()
    except OSError:
        return False

    if len(data) < 33 or not data.startswith(_PNG_MAGIC):
        return False

    pos = 8
    saw_ihdr = False
    idat_bytes = 0
    saw_iend = False
    png_w = 0
    png_h = 0

    while pos + 12 <= len(data):
        chunk_len = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        data_start = pos + 8
        data_end = data_start + chunk_len
        crc_end = data_end + 4
        if crc_end > len(data):
            return False
        chunk_data = data[data_start:data_end]
        expected_crc = struct.unpack(">I", data[data_end:crc_end])[0]
        actual_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            return False

        if not saw_ihdr:
            if chunk_type != b"IHDR" or chunk_len != 13:
                return False
            png_w, png_h = struct.unpack(">II", chunk_data[:8])
            if png_w <= 0 or png_h <= 0:
                return False
            saw_ihdr = True
        elif chunk_type == b"IDAT":
            idat_bytes += chunk_len
        elif chunk_type == b"IEND":
            if chunk_len != 0:
                return False
            saw_iend = True
            break
        pos = crc_end

    if not (saw_ihdr and idat_bytes > 0 and saw_iend):
        return False
    if expected_w is not None and abs(png_w - expected_w) > 2:
        return False
    if expected_h is not None and abs(png_h - expected_h) > 2:
        return False
    return True


def _locate_rasterizer_exe(tool: str) -> str | None:
    if tool == "rsvg":
        return shutil.which("rsvg-convert")
    if tool == "resvg":
        return shutil.which("resvg")
    if tool == "chrome":
        return _find_headless_chrome()
    if tool == "inkscape":
        return shutil.which("inkscape")
    return None


def _run_single_rasterizer(
    tool: str,
    svg_path: Path,
    png_path: Path,
    width: int,
    height: int,
) -> tuple[bool, str]:
    """Attempt rasterization with one named tool using a collision-free unique temp file."""
    # P1-10: Locate executable BEFORE creating or touching any temp file!
    exe = _locate_rasterizer_exe(tool)
    if not exe:
        return False, f"{tool} not found"

    tmp_out: Path | None = None
    chrome_profile: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=str(png_path.parent),
            prefix=f".{png_path.stem}.",
            suffix=".png",
            delete=False,
        ) as handle:
            tmp_out = Path(handle.name)

        if tool == "rsvg":
            cmd = [exe, "-z", "2", str(svg_path), "-o", str(tmp_out)]
        elif tool == "resvg":
            cmd = [exe, "--zoom", "2", str(svg_path), str(tmp_out)]
        elif tool == "chrome":
            chrome_profile = tempfile.mkdtemp(prefix="aipane-postmortem-chrome-")
            cmd = [
                exe,
                "--headless",
                "--disable-gpu",
                "--use-mock-keychain",
                "--password-store=basic",
                f"--user-data-dir={chrome_profile}",
                "--force-device-scale-factor=2",
                f"--window-size={int(width)},{int(height)}",
                f"--screenshot={tmp_out}",
                svg_path.resolve().as_uri(),
            ]
        elif tool == "inkscape":
            cmd = [
                exe,
                "--export-type=png",
                "--export-dpi=192",
                str(svg_path),
                "-o",
                str(tmp_out),
            ]
        else:
            return False, f"unsupported rasterizer: {tool}"

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode == 0 and _is_valid_png(
            tmp_out, expected_w=int(width) * 2, expected_h=int(height) * 2
        ):
            os.replace(tmp_out, png_path)
            tmp_out = None
            return True, f"ok:{tool}"
        err = (proc.stderr or proc.stdout or f"rc={proc.returncode} or invalid PNG").strip()
        return False, f"{tool} failed: {err[:160]}"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{tool} error: {exc}"
    finally:
        if tmp_out is not None and tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        if chrome_profile:
            shutil.rmtree(chrome_profile, ignore_errors=True)


def rasterize_svg(
    svg_path: Path,
    png_path: Path,
    *,
    width: int,
    height: int,
    rasterizer: str = "auto",
    require_png: bool = False,
) -> tuple[Path | None, str]:
    """Rasterize ``svg_path`` to 2x PNG via safe cross-platform chain."""
    if rasterizer not in VALID_RASTERIZERS:
        raise ValueError(
            f"rasterizer must be one of {VALID_RASTERIZERS}, got {rasterizer!r}"
        )
    if rasterizer == "none":
        if require_png:
            raise MissingRasterizerError(
                "PNG output required (--require-png) but rasterizer='none'"
            )
        return None, "skipped_no_rasterizer"

    candidates = (
        ["rsvg", "resvg", "chrome", "inkscape"]
        if rasterizer == "auto"
        else [rasterizer]
    )
    errors: list[str] = []
    for tool in candidates:
        ok, detail = _run_single_rasterizer(tool, svg_path, png_path, width, height)
        if ok:
            return png_path, detail
        errors.append(detail)

    if require_png:
        raise MissingRasterizerError(
            "No working SVG->PNG rasterizer available "
            f"(tried {', '.join(candidates)}; {'; '.join(errors)}). "
            "Install librsvg (rsvg-convert) or resvg."
        )
    return None, "skipped_no_rasterizer"


# ---------------------------------------------------------------------------
# Markdown Report Generator (<run_id>.md) — context-aware escaping & real DAG
# ---------------------------------------------------------------------------


def _yaml_quote(value: Any) -> str:
    clean = "".join(ch for ch in str(value) if _is_xml10_char(ch))
    text = (
        clean.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\t", " ")
    )
    return f'"{text}"'


def _md_inline(value: Any) -> str:
    """Context-aware Markdown escaping preventing link/image/wikilink/HTML injection."""
    if value is None:
        return "—"
    text = " ".join(str(value).split())
    if not text:
        return "—"
    text = (
        text.replace("\\", "\\\\")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )
    return text


def _md_cell(value: Any) -> str:
    if value is None:
        return "—"
    text = _md_inline(value)
    return text.replace("|", "\\|")


def _md_code(value: Any, *, in_table: bool = False) -> str:
    """Safely wrap untrusted text in an inline Markdown code span."""
    text = " ".join(str(value or "").split())
    if not text:
        return "—"
    if in_table:
        text = text.replace("|", "\\|")
    max_run = 0
    cur_run = 0
    for ch in text:
        if ch == "`":
            cur_run += 1
            if cur_run > max_run:
                max_run = cur_run
        else:
            cur_run = 0
    fence = "`" * (max_run + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _safe_image_basename(image_filename: str) -> str:
    name = Path(str(image_filename).strip()).name
    if not name or not _SAFE_FILENAME_RE.match(name):
        raise ValueError(f"unsafe image filename for Markdown embed: {image_filename!r}")
    return name


def _mermaid_label(text: str) -> str:
    clean = " ".join(str(text).split())
    for ch in ('"', "<", ">", "[", "]", "{", "}", "|", ";", "#"):
        clean = clean.replace(ch, "'" if ch == '"' else " ")
    clean = clean.replace("-->", "->").replace("-.->", "->").replace("%%", "")
    return " ".join(clean.split())


def _build_mermaid_flowchart(prep: _PreparedRun) -> str:
    """Build compact inline Mermaid ``flowchart LR`` strictly <= 10 lines from real edges,
    using collision-free node IDs (``n0``, ``n1``, ...).
    """
    lines: list[str] = ["flowchart LR"]
    n = len(prep.phases)
    if n == 0:
        lines.append('  n0["① 全流程"]')
        return "\n".join(lines)

    # P2-18: Collision-free internal Mermaid IDs keyed by exact phase id
    id_map = {ph.id: f"n{i}" for i, ph in enumerate(prep.phases)}
    phase_map = {ph.id: ph for ph in prep.phases}
    declared: set[str] = set()

    def _tok(pid: str) -> str:
        nid = id_map[pid]
        if pid not in declared:
            declared.add(pid)
            ph = phase_map[pid]
            lbl = _mermaid_label(
                f"{circled_num(ph.index)} {ph.label} {schema.format_duration(ph.duration_s)}"
            )
            return f'{nid}["{lbl}"]'
        return nid

    rework_lines: list[str] = []
    for fp, tp, albl in prep.rework_arcs[:2]:
        if fp in id_map and tp in id_map:
            rlbl = _mermaid_label(albl or "返工")
            rework_lines.append(f'  {id_map[fp]} -.->|"{rlbl}"| {id_map[tp]}')

    # Build real normal edge adjacency
    out_adj: dict[str, list[str]] = {}
    in_deg: dict[str, int] = {ph.id: 0 for ph in prep.phases}
    for fp, tp, _ek in prep.normal_edges:
        out_adj.setdefault(fp, []).append(tp)
        in_deg[tp] = in_deg.get(tp, 0) + 1

    edge_lines: list[str] = []
    visited_edges: set[tuple[str, str]] = set()

    # Trace maximal chains for pure linear runs, and compact multi-target fanout lines
    for ph in prep.phases:
        outs = [tp for tp in out_adj.get(ph.id, []) if (ph.id, tp) not in visited_edges]
        if not outs:
            continue
        if len(outs) > 1:
            for tp in outs:
                visited_edges.add((ph.id, tp))
            rhs = " & ".join(_tok(tp) for tp in outs)
            edge_lines.append(f"  {_tok(ph.id)} --> {rhs}")
        else:
            chain: list[str] = [ph.id]
            cur = ph.id
            while True:
                c_outs = [t for t in out_adj.get(cur, []) if (cur, t) not in visited_edges]
                if len(c_outs) != 1:
                    break
                nxt = c_outs[0]
                if nxt in chain:
                    visited_edges.add((cur, nxt))
                    chain.append(nxt)
                    break
                visited_edges.add((cur, nxt))
                chain.append(nxt)
                cur = nxt
                if in_deg.get(cur, 0) > 1 or len(out_adj.get(cur, [])) != 1:
                    break
            edge_lines.append("  " + " --> ".join(_tok(pid) for pid in chain))

    # Emit any isolated phases not connected by normal edges
    for ph in prep.phases:
        if ph.id not in declared:
            edge_lines.append(f"  {_tok(ph.id)}")

    # Compact edge_lines if total would exceed 10 lines
    max_edge_lines = max(1, 9 - len(rework_lines))
    if len(edge_lines) > max_edge_lines:
        packed: list[str] = []
        per_line = math.ceil(len(edge_lines) / max_edge_lines)
        for i in range(0, len(edge_lines), per_line):
            chunk = [ln.strip() for ln in edge_lines[i : i + per_line]]
            packed.append("  " + "; ".join(chunk))
        edge_lines = packed

    lines.extend(edge_lines)
    lines.extend(rework_lines)
    return "\n".join(lines[:10])


def build_markdown(run: dict[str, Any], *, image_filename: str) -> str:
    """Generate Obsidian-friendly Markdown postmortem report with YAML frontmatter,
    safe fixed-alt image embed, real-DAG compact Mermaid flowchart, objective
    telemetry tables (with 序号 column), evidence-anchored evaluations, decisions,
    friction, grouped coverage gaps, and ALL takeaways.
    """
    prep = _prepare_run(run)
    safe_img = _safe_image_basename(image_filename)
    date_str = (
        prep.started_display_dt.strftime("%Y-%m-%d")
        if prep.started_display_dt is not None
        else str((run.get("timing") or {}).get("started_at") or "")[:10] or "unknown"
    )

    raw_actors = run.get("actors") if isinstance(run.get("actors"), list) else []
    actor_map = {
        str(a["actor_id"]): a
        for a in raw_actors
        if isinstance(a, dict) and a.get("actor_id")
    }
    models_seen: list[str] = []
    for a in raw_actors:
        if not isinstance(a, dict):
            continue
        ck = str(a.get("canonical_key") or "").strip()
        if ck and ck not in models_seen:
            models_seen.append(ck)

    tags: list[str] = ["aipane-postmortem"]
    for t in (prep.task_kind, prep.outcome):
        if t and t not in tags:
            tags.append(t)

    out: list[str] = []
    # 1. YAML Frontmatter (P2-22: includes schema_version & tags)
    out.append("---")
    out.append(f"schema_version: {_yaml_quote(schema.SCHEMA_VERSION)}")
    out.append(f"run_id: {_yaml_quote(prep.run_id)}")
    out.append(f"date: {_yaml_quote(date_str)}")
    out.append(f"title: {_yaml_quote(prep.title)}")
    out.append(f"task_kind: {_yaml_quote(prep.task_kind)}")
    out.append(f"outcome: {_yaml_quote(prep.outcome)}")
    out.append(f"wall_s: {int(round(prep.wall_s))}")
    if prep.parallel_speedup is not None:
        out.append(f"parallel_speedup: {prep.parallel_speedup:.2f}")
    else:
        out.append("parallel_speedup: null")
    out.append(f"shape_signature: {_yaml_quote(prep.shape_signature)}")
    if models_seen:
        out.append("models:")
        for m in models_seen:
            out.append(f"  - {_yaml_quote(m)}")
    else:
        out.append("models: []")
    out.append("tags:")
    for tg in tags:
        out.append(f"  - {_yaml_quote(tg)}")
    out.append("---")
    out.append("")

    # 2. Title & Safe Fixed-Alt Visual Embed (P1-03)
    out.append(f"# {_md_inline(prep.title)}")
    out.append("")
    out.append(f"> {_md_inline(prep.subtitle)}")
    out.append("")
    out.append(f"![Postmortem timeline]({safe_img})")
    out.append("")

    # 3. Grouped Coverage Gaps Callout (Dogfood #3)
    if prep.coverage_gap_groups:
        out.append("> [!WARNING] 遥测覆盖缺口（Coverage Gaps）")
        for grp in prep.coverage_gap_groups:
            actor_note = ""
            if grp.actors:
                actor_list = ", ".join(_md_code(a) for a in grp.actors)
                actor_note = f"（涉及：{actor_list}）"
            if grp.code and grp.text:
                out.append(f"> - **{_md_inline(grp.code)}**{actor_note}：{_md_inline(grp.text)}")
            elif grp.code:
                out.append(f"> - **{_md_inline(grp.code)}**{actor_note}")
            else:
                out.append(f"> - {_md_inline(grp.text)}{actor_note}")
        out.append("")

    # 4. Compact Real-DAG Mermaid Flowchart
    out.append("## 拓扑流程")
    out.append("")
    if prep.shape_signature:
        out.append(f"- 形态签名：{_md_code(prep.shape_signature)}")
        out.append("")
    out.append("```mermaid")
    out.append(_build_mermaid_flowchart(prep))
    out.append("```")
    out.append("")

    # 5. Stage Telemetry Table (P2-19: denominator is real timing.wall_s)
    out.append("## 阶段耗时遥测")
    out.append("")
    share_col = "墙钟占比（可重叠）" if prep.phases_overlap else "墙钟占比"
    out.append(f"| 序号 | 阶段 | 类别 | 拓扑 | 耗时 | {share_col} | 参与节点 |")
    out.append("|---:|---|---|---|---:|---:|---:|")
    wall_denom = prep.wall_s if prep.wall_s > 0 else (sum(p.duration_s for p in prep.phases) or 1.0)
    for idx, ph in enumerate(prep.phases, start=1):
        pct = (ph.duration_s / wall_denom) * 100.0
        phase_disp = f"{circled_num(ph.index)} {ph.label}"
        act_str = str(ph.actor_count) if ph.actor_count else "—"
        out.append(
            f"| {idx} | {_md_cell(phase_disp)} "
            f"| {_md_cell(CATEGORY_ZH.get(ph.category, ph.category))} "
            f"| {_md_cell(TOPOLOGY_ZH.get(ph.topology, ph.topology))} "
            f"| {schema.format_duration(ph.duration_s)} "
            f"| {pct:.1f}% "
            f"| {act_str} |"
        )
    if prep.phases_overlap or (prep.idle_gap_s >= 1.0 and prep.wall_s > 0):
        notes: list[str] = []
        if prep.phases_overlap:
            notes.append("部分阶段时间重叠，各行占总墙钟比例之和可能超过 100%")
        if prep.idle_gap_s >= 1.0 and prep.wall_s > 0:
            gap_pct = (prep.idle_gap_s / wall_denom) * 100.0
            notes.append(
                f"阶段间存在 {schema.format_duration(prep.idle_gap_s)}（{gap_pct:.1f}%）未归类空档"
            )
        out.append("")
        out.append("> 注：" + "；".join(notes) + "。")
    out.append("")

    # 6. Actor / Span Telemetry Table (with 序号 column)
    raw_spans = run.get("spans") if isinstance(run.get("spans"), list) else []
    phase_labels = {p.id: f"{circled_num(p.index)} {p.label}" for p in prep.phases}
    if raw_spans:
        out.append("## 参与者执行遥测")
        out.append("")
        out.append(
            "| 序号 | 角色 | 模型 (`harness:model@effort`) | 阶段 | 耗时 | 关键/长尾 | 轮次 / 工具 / 错误 | 缓存命中 |"
        )
        out.append("|---:|---|---|---|---:|---|---|---:|")
        # Build quick straggler lookup matching _prepare_run (P1-19)
        real_strag_ids = {
            s.span_id for ln in prep.lanes for s in ln.spans if s.is_straggler and s.straggler_tail_s > 0
        }
        for idx, sp in enumerate(raw_spans, start=1):
            if not isinstance(sp, dict):
                continue
            sid = str(sp.get("span_id") or "")
            aid = str(sp.get("actor_id") or "")
            actor = actor_map.get(aid, {})
            role = str(sp.get("role") or "other")
            label = str(actor.get("label") or ROLE_SHORT.get(role, role))
            mkey = str(actor.get("canonical_key") or aid)
            pid = sp.get("phase_id")
            plbl = phase_labels.get(str(pid), "—") if pid else "—"
            dur = schema.format_duration(sp.get("duration_s"))
            flags: list[str] = []
            if sp.get("is_critical"):
                flags.append("关键路径")
            if sid in real_strag_ids:
                flags.append("长尾")
            flag_str = " / ".join(flags) if flags else "—"

            tel = sp.get("telemetry") if isinstance(sp.get("telemetry"), dict) else {}
            turns = tel.get("turns")
            tcalls = tel.get("tool_calls")
            terrs = tel.get("tool_errors")
            if turns is None and tcalls is None and terrs is None:
                ops_str = "—"
            else:
                t_s = str(turns) if turns is not None else "—"
                c_s = str(tcalls) if tcalls is not None else "—"
                e_s = str(terrs) if terrs is not None else "—"
                ops_str = f"{t_s} / {c_s} / {e_s}"

            tokens = tel.get("tokens") if isinstance(tel.get("tokens"), dict) else {}
            chr_val = tokens.get("cache_hit_ratio")
            if isinstance(chr_val, (int, float)) and not isinstance(chr_val, bool):
                cache_str = f"{chr_val * 100:.1f}%"
            else:
                cache_str = "—"

            out.append(
                f"| {idx} | {_md_cell(label)} | {_md_code(mkey, in_table=True)} | {_md_cell(plbl)} "
                f"| {dur} | {flag_str} | {ops_str} | {cache_str} |"
            )
        out.append("")

    # 7. Evidence-Anchored Model Evaluation Table (P1-26 reads nested role_metrics)
    eval_rows: list[tuple[str, str, str, str, str, str]] = []
    for sp in raw_spans:
        if not isinstance(sp, dict):
            continue
        ev = sp.get("eval")
        if not isinstance(ev, dict):
            continue
        cclass = ev.get("contribution_class")
        rigor = ev.get("verification_rigor")
        badges = _extract_badges(sp)
        evidence = ev.get("evidence") if isinstance(ev.get("evidence"), list) else []
        ft, fh, fa = _extract_review_metrics(ev)
        if not (cclass or rigor or badges or evidence or ft is not None):
            continue
        aid = str(sp.get("actor_id") or "")
        actor = actor_map.get(aid, {})
        mkey = str(actor.get("canonical_key") or aid)
        role_raw = str(sp.get("role") or "other")
        role = ROLE_SHORT.get(role_raw, role_raw)
        badge_str = " ".join(f"{BADGE_GLYPH.get(k, '•')} {t}" for k, t in badges) or "—"

        ev_parts: list[str] = []
        if ft is not None and ft > 0:
            rm_bits: list[str] = []
            if fh is not None:
                rm_bits.append(f"事实属实 {fh}/{ft} ({fh / ft * 100:.1f}%)")
            if fa is not None:
                rm_bits.append(f"采纳修复 {fa}/{ft} ({fa / ft * 100:.1f}%)")
            if rm_bits:
                ev_parts.append(" / ".join(rm_bits))
        for item in evidence[:2]:
            if isinstance(item, dict):
                sm = str(item.get("summary") or "").strip()
                rf = str(item.get("ref") or "").strip()
                if sm and rf:
                    ev_parts.append(f"{_md_cell(sm)} ({_md_code(rf, in_table=True)})")
                elif sm:
                    ev_parts.append(_md_cell(sm))
        ev_str = "；".join(ev_parts) if ev_parts else "—"
        eval_rows.append(
            (
                mkey,
                role,
                CONTRIBUTION_ZH.get(str(cclass or ""), str(cclass or "—")),
                RIGOR_ZH.get(str(rigor or ""), str(rigor or "—")),
                badge_str,
                ev_str,
            )
        )

    out.append("## 模型表现与证据锚定评估")
    out.append("")
    if eval_rows:
        out.append("| 序号 | 模型 | 角色 | 贡献档位 | 验证严谨度 | 徽章 | 核心证据与引用 |")
        out.append("|---:|---|---|---|---|---|---|")
        for idx, (mkey, role, cclass, rigor, bstr, evstr) in enumerate(eval_rows, start=1):
            out.append(
                f"| {idx} | {_md_code(mkey, in_table=True)} | {_md_cell(role)} | {_md_cell(cclass)} "
                f"| {_md_cell(rigor)} | {_md_cell(bstr)} | {evstr} |"
            )
    else:
        out.append("本次运行尚未补充定性评估（`eval` 为空），上方图表与表格仅展示客观遥测数据。")
    out.append("")

    # 8. Decisions
    decisions = run.get("decisions") if isinstance(run.get("decisions"), list) else []
    if decisions:
        out.append("## 关键决策记录")
        out.append("")
        out.append("| 序号 | 议题 | 采纳方案 | 证据引用 |")
        out.append("|---:|---|---|---|")
        for idx, dec in enumerate(decisions, start=1):
            if not isinstance(dec, dict):
                continue
            out.append(
                f"| {idx} | {_md_cell(dec.get('topic'))} "
                f"| {_md_cell(dec.get('winning_choice'))} "
                f"| {_md_code(dec.get('evidence_ref'), in_table=True)} |"
            )
        out.append("")

    # 9. Friction
    friction = run.get("friction") if isinstance(run.get("friction"), list) else []
    if friction:
        out.append("## 摩擦与瓶颈")
        out.append("")
        out.append("| 序号 | 类别 | 摘要 | 证据引用 |")
        out.append("|---:|---|---|---|")
        for idx, fric in enumerate(friction, start=1):
            if not isinstance(fric, dict):
                continue
            out.append(
                f"| {idx} | {_md_cell(fric.get('category'))} "
                f"| {_md_cell(fric.get('summary'))} "
                f"| {_md_code(fric.get('evidence_ref'), in_table=True)} |"
            )
        out.append("")

    # 10. Takeaways (P2-22: ALL takeaways preserved in Markdown!) & Crystallization
    out.append("## 复盘结论")
    out.append("")
    for lbl, txt in prep.all_takeaways:
        if lbl:
            out.append(f"- **{_md_inline(lbl)}**：{_md_inline(txt)}")
        else:
            out.append(f"- {_md_inline(txt)}")

    topo_dict = run.get("topology") if isinstance(run.get("topology"), dict) else {}
    cryst = topo_dict.get("crystallization")
    if isinstance(cryst, dict):
        tier = cryst.get("reusability_tier")
        suggestion = str(cryst.get("suggestion") or "").strip()
        if tier or suggestion:
            out.append("")
            out.append("## 工作流沉淀建议")
            out.append("")
            if tier:
                out.append(f"- 复用层级：{_md_code(tier)}")
            if suggestion:
                out.append(f"- 建议：{_md_inline(suggestion)}")
    out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Grounded AI-Poster Prompt Exporter (--prompt-out)
# ---------------------------------------------------------------------------


def build_poster_prompt(run: dict[str, Any], theme: str = "light") -> str:
    """Export a grounded, factual editorial infographic prompt from ``run.json``."""
    prep = _prepare_run(run)
    pal = PALETTES[theme if theme in VALID_THEMES else "light"]
    bg_desc = (
        f"warm editorial paper background ({pal['canvas_bg']}) with deep slate ink ({pal['ink_primary']})"
        if theme == "light"
        else f"deep dark slate background ({pal['canvas_bg']}) with crisp off-white ink ({pal['ink_primary']})"
    )

    lines: list[str] = [
        "# Grounded Multi-Agent Postmortem Editorial Poster Prompt",
        "",
        "## Visual Direction",
        f"- Style: Clean editorial data-journalism infographic (NYT / Linear aesthetic), {bg_desc}.",
        f"- Semantic category palette: think={pal['categories']['think']['solid']}, "
        f"build={pal['categories']['build']['solid']}, review={pal['categories']['review']['solid']}, "
        f"ship={pal['categories']['ship']['solid']}, prep={pal['categories']['prep']['solid']}, "
        f"rework={pal['rework_accent']}.",
        "- Layout: 4 horizontal bands — (1) Header + tabular KPI strip, (2) Macro phase flow ribbon "
        "with dashed amber rework arc, (3) True-scale linear swimlane timeline with proportional bars, "
        "(4) Footer with 100% stacked time bar + concise takeaway bullets.",
        "- Typography guardrails: Large legible sans-serif Chinese headings + monospace durations; "
        "keep bar lengths strictly proportional to durations; NEVER invent extra numbers or distort micro-CJK strokes.",
        "",
        "## Grounded Facts (Use Verbatim — Do Not Fabricate)",
        f"- Title: {prep.title}",
        f"- Subtitle: {prep.subtitle}",
        "- KPI Strip: " + " | ".join(f"{k}: {v}" for k, v, _tone in prep.kpis),
    ]
    if prep.shape_signature:
        lines.append(f"- Workflow Shape: {prep.shape_signature}")
    lines.append("")
    lines.append("## Phases (In Exact Order & Duration)")
    for ph in prep.phases:
        lines.append(
            f"- {circled_num(ph.index)} {ph.label} [{ph.category}/{ph.topology}]: "
            f"{schema.format_duration(ph.duration_s)}"
        )
    if prep.rework_arcs:
        lines.append(
            "- Rework Loops: "
            + "; ".join(f"{fp} -> {tp} ({lbl})" for fp, tp, lbl in prep.rework_arcs)
        )

    lines.append("")
    lines.append("## Key Actor Lanes & Evidence-Anchored Badges")
    for ln in prep.lanes[:12]:
        total_d = sum(s.duration_s for s in ln.spans)
        badges = [
            f"{BADGE_GLYPH.get(k, '•')}{t}"
            for s in ln.spans
            for k, t in s.badges
        ][:2]
        if any(s.is_straggler and s.straggler_tail_s > 0 for s in ln.spans) and len(badges) < 2:
            badges.append("▲长尾")
        b_suffix = f" [{' · '.join(badges)}]" if badges else ""
        lines.append(
            f"- {ln.role_label} ({ln.model_key}): {schema.format_duration(total_d)}{b_suffix}"
        )

    lines.append("")
    lines.append("## Takeaways")
    for lbl, txt in prep.all_takeaways:
        prefix = f"{lbl}: " if lbl else ""
        lines.append(f"- {prefix}{txt}")
    if prep.coverage_gaps:
        lines.append("")
        lines.append("## Coverage Gaps (Do Not Fabricate Missing Metrics)")
        for g in prep.coverage_gaps:
            lines.append(f"- {g}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public Entrypoint (P0-02: validate + safe_child_path BEFORE mkdir/write!)
# ---------------------------------------------------------------------------


def render_run(
    run: dict[str, Any],
    out_dir: Path,
    *,
    report_dir: Path | None = None,
    theme: str = "light",
    rasterizer: str = "auto",
    require_png: bool = False,
    prompt_out: Path | None = None,
) -> dict[str, Any]:
    """Render ``run.json`` to deterministic SVG, optional 2x PNG, Markdown report,
    optional report mirror copy, and optional grounded AI-poster prompt.
    """
    if theme not in VALID_THEMES:
        raise ValueError(f"theme must be one of {VALID_THEMES}, got {theme!r}")
    if rasterizer not in VALID_RASTERIZERS:
        raise ValueError(
            f"rasterizer must be one of {VALID_RASTERIZERS}, got {rasterizer!r}"
        )

    # P0-02: Validate run strictly BEFORE mkdir or ANY write!
    ok, errors, warnings = schema.validate_run(run)
    if not ok:
        raise schema.ValidationError(errors, warnings)

    clean_run = schema.sanitize_obj(run)
    run_id = str(clean_run["run_id"]).strip()

    target_dir = Path(out_dir)
    svg_path = schema.safe_child_path(target_dir, f"{run_id}.svg")
    png_target = schema.safe_child_path(target_dir, f"{run_id}.png")
    md_path = schema.safe_child_path(target_dir, f"{run_id}.md")

    # P2-21: Build & validate SVG XML BEFORE creating directories or publishing files!
    svg_text, geometry = build_svg(clean_run, theme=theme)
    if not geometry["svg_valid_xml"]:
        raise ValueError("generated SVG failed XML validation; refusing to publish")

    target_dir.mkdir(parents=True, exist_ok=True)
    schema.atomic_write_text(svg_path, svg_text)

    png_path, png_status = rasterize_svg(
        svg_path,
        png_target,
        width=int(geometry["width"]),
        height=int(geometry["height"]),
        rasterizer=rasterizer,
        require_png=require_png,
    )

    image_filename = png_path.name if png_path is not None else svg_path.name
    md_text = build_markdown(clean_run, image_filename=image_filename)
    schema.atomic_write_text(md_path, md_text)

    prompt_written: Path | None = None
    if prompt_out is not None:
        prompt_written = Path(prompt_out)
        schema.atomic_write_text(prompt_written, build_poster_prompt(clean_run, theme=theme))

    mirror_dir = (
        Path(report_dir)
        if report_dir is not None
        else schema.resolve_report_mirror_dir(None)
    )
    mirror_paths: list[str] = []
    if mirror_dir is not None:
        to_copy = [md_path, svg_path]
        if png_path is not None and png_path.is_file():
            to_copy.append(png_path)
        mirror_dsts = [schema.safe_child_path(mirror_dir, src.name) for src in to_copy]
        mirror_dir.mkdir(parents=True, exist_ok=True)
        if mirror_dir.resolve() != target_dir.resolve():
            for src, dst in zip(to_copy, mirror_dsts):
                shutil.copy2(src, dst)
                mirror_paths.append(str(dst))

    return {
        "run_id": run_id,
        "svg_path": str(svg_path),
        "png_path": str(png_path) if png_path is not None else None,
        "png_status": png_status,
        "md_path": str(md_path),
        "prompt_path": str(prompt_written) if prompt_written is not None else None,
        "mirror_paths": mirror_paths,
        "theme": theme,
        "geometry": geometry,
    }

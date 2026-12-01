#!/usr/bin/env python3
"""Generate dual-theme SVGs and the animated workflow demo GIF for aipane.

All terminal content, paths, session IDs, and project names are 100% synthetic.
No live personal sessions, home paths, or desktop windows are touched.
"""

from __future__ import annotations

import argparse
import html
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "docs" / "assets"

MONO = "ui-monospace, 'SF Mono', Menlo, Monaco, Consolas, 'Liberation Mono', monospace"
SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"

THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "outer_bg": "#0f1117",
        "win_bg": "#181a22",
        "win_bg_alt": "#151720",
        "win_stroke": "#2e3344",
        "chrome_bg": "#13151c",
        "status_bg": "#12141b",
        "status_border": "#262b3a",
        "divider": "#2f3547",
        "divider_active": "#5b8def",
        "title_fg": "#9aa3b8",
        "fg": "#dce2f0",
        "fg_muted": "#7d869c",
        "fg_dim": "#5c657a",
        "prompt_bg": "#222736",
        "active_pill_bg": "#2b4c8c",
        "active_pill_fg": "#e6eefc",
        "tab_active_bg": "#273859",
        "tab_active_fg": "#eef4ff",
        "sync_red": "#f06b6b",
        "sync_badge_bg": "#e7c567",
        "sync_badge_fg": "#14161e",
        "accent_blue": "#6ea1ff",
        "accent_cyan": "#5ccfe6",
        "accent_orange": "#f2ae72",
        "accent_green": "#7cc992",
        "accent_purple": "#c397d8",
        "accent_yellow": "#e7c567",
        "accent_red": "#f06b6b",
        "overlay_dim": "rgba(9, 11, 16, 0.36)",
        "popup_bg": "#1d202b",
        "popup_border": "#5b8def",
        "popup_sel_bg": "#28344d",
        "popup_preview_bg": "#161922",
        "badge_bg": "#1e2a3f",
        "badge_fg": "#8cb8ff",
        "badge_border": "#36507d",
        # Architecture diagram tokens
        "card_bg": "#171a24",
        "card_alt_bg": "#1d2230",
        "card_stroke": "#2e3548",
        "subcard_bg": "#131620",
        "chip_bg": "#202636",
        "chip_stroke": "#364059",
        "arrow": "#6ea1ff",
        "arrow_muted": "#5a6782",
        "shadow_opacity": "0.28",
        "popup_shadow_opacity": "0.42",
    },
    "light": {
        "outer_bg": "#f2ede7",
        "win_bg": "#faf6f0",
        "win_bg_alt": "#f5efe7",
        "win_stroke": "#d6cdc2",
        "chrome_bg": "#efe9e0",
        "status_bg": "#ebe4da",
        "status_border": "#d5ccc0",
        "divider": "#d5ccc0",
        "divider_active": "#2f65b9",
        "title_fg": "#5c5650",
        "fg": "#2b2825",
        "fg_muted": "#6e675f",
        "fg_dim": "#8d857b",
        "prompt_bg": "#ede6dc",
        "active_pill_bg": "#2f65b9",
        "active_pill_fg": "#ffffff",
        "tab_active_bg": "#d7e5fb",
        "tab_active_fg": "#1c3f7a",
        "sync_red": "#c94048",
        "sync_badge_bg": "#e0b441",
        "sync_badge_fg": "#211d18",
        "accent_blue": "#265db0",
        "accent_cyan": "#1b7888",
        "accent_orange": "#b8621b",
        "accent_green": "#2b7a4b",
        "accent_purple": "#7c4d9b",
        "accent_yellow": "#946b00",
        "accent_red": "#c94048",
        "overlay_dim": "rgba(43, 40, 37, 0.14)",
        "popup_bg": "#fffdf9",
        "popup_border": "#2f65b9",
        "popup_sel_bg": "#e6effc",
        "popup_preview_bg": "#f7f2eb",
        "badge_bg": "#e5eefc",
        "badge_fg": "#214f9a",
        "badge_border": "#bed3f7",
        # Architecture diagram tokens
        "card_bg": "#fffdf9",
        "card_alt_bg": "#f5efe7",
        "card_stroke": "#d6cdc2",
        "subcard_bg": "#faf6f0",
        "chip_bg": "#efe9e0",
        "chip_stroke": "#cfc5b8",
        "arrow": "#2f65b9",
        "arrow_muted": "#7d756c",
        "shadow_opacity": "0.14",
        "popup_shadow_opacity": "0.22",
    },
}


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def assert_synthetic(svg: str) -> None:
    forbidden = [
        r"/Users/(?!YOU/)",
        r"/home/",
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    ]
    for pat in forbidden:
        if re.search(pat, svg, re.IGNORECASE):
            raise ValueError(f"Generated SVG failed synthetic privacy guard ({pat})")


def window_shell_open(
    theme: str,
    title: str,
    aria_label: str,
    step_badge: str = "",
) -> list[str]:
    t = THEMES[theme]
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 720" width="1200" height="720" role="img" aria-label="{esc(aria_label)}">',
        "  <defs>",
        '    <filter id="winShadow" x="-4%" y="-4%" width="108%" height="110%">',
        f'      <feDropShadow dx="0" dy="8" stdDeviation="10" flood-color="#000000" flood-opacity="{t["shadow_opacity"]}"/>',
        "    </filter>",
        '    <filter id="popupShadow" x="-6%" y="-6%" width="112%" height="116%">',
        f'      <feDropShadow dx="0" dy="10" stdDeviation="14" flood-color="#000000" flood-opacity="{t["popup_shadow_opacity"]}"/>',
        "    </filter>",
        '    <clipPath id="winClip"><rect x="16" y="16" width="1168" height="688" rx="12"/></clipPath>',
        "  </defs>",
        f'  <rect width="1200" height="720" rx="16" fill="{t["outer_bg"]}"/>',
        '  <g filter="url(#winShadow)">',
        f'    <rect x="16" y="16" width="1168" height="688" rx="12" fill="{t["win_bg"]}" stroke="{t["win_stroke"]}" stroke-width="1.5"/>',
        "  </g>",
        '  <g clip-path="url(#winClip)">',
        f'    <rect x="16" y="16" width="1168" height="38" fill="{t["chrome_bg"]}"/>',
        f'    <line x1="16" y1="54" x2="1184" y2="54" stroke="{t["win_stroke"]}" stroke-width="1"/>',
        '    <circle cx="38" cy="35" r="6" fill="#ff5f57"/>',
        '    <circle cx="58" cy="35" r="6" fill="#febc2e"/>',
        '    <circle cx="78" cy="35" r="6" fill="#28c840"/>',
    ]
    if step_badge:
        lines.append(
            f'    <text x="104" y="40" font-family="{MONO}" font-size="12.2" font-weight="600" fill="{t["title_fg"]}">{esc(title)}</text>'
        )
        badge_w = min(490, max(210, int(len(step_badge) * 7.4) + 26))
        badge_x = 1172 - badge_w
        lines.append(
            f'    <rect x="{badge_x}" y="23" width="{badge_w}" height="24" rx="6" fill="{t["badge_bg"]}" stroke="{t["badge_border"]}" stroke-width="1"/>'
        )
        lines.append(
            f'    <text x="{badge_x + badge_w / 2:g}" y="39" text-anchor="middle" font-family="{MONO}" font-size="11.5" font-weight="700" fill="{t["badge_fg"]}">{esc(step_badge)}</text>'
        )
    else:
        lines.append(
            f'    <text x="600" y="40" text-anchor="middle" font-family="{MONO}" font-size="12.5" font-weight="600" fill="{t["title_fg"]}">{esc(title)}</text>'
        )
    return lines


def status_bar(
    theme: str,
    *,
    active_pulse: str = "▓",
    sync_badge: str = "SYNC 2/3",
    right_note: str = "tmux-window-wrap · subscript agent count + live activity",
    clock: str = "11-30 17:04",
) -> list[str]:
    t = THEMES[theme]
    lines = [
        f'    <rect x="16" y="652" width="1168" height="52" fill="{t["status_bg"]}"/>',
        f'    <line x1="16" y1="652" x2="1184" y2="652" stroke="{t["status_border"]}" stroke-width="1.5"/>',
        f'    <text x="30" y="670" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["accent_blue"]}">work</text>',
        f'    <rect x="86" y="656" width="154" height="20" rx="4" fill="{t["tab_active_bg"]}"/>',
        f'    <text x="95" y="670" font-family="{MONO}" font-size="12.2" font-weight="700" fill="{t["tab_active_fg"]}">1:payment-core₃* <tspan fill="{t["accent_blue"]}">{esc(active_pulse)}</tspan></text>',
        f'    <text x="256" y="670" font-family="{MONO}" font-size="12.2" fill="{t["fg_muted"]}">2:mcp-gateway₂ <tspan fill="{t["title_fg"]}">{esc(active_pulse)}</tspan>   3:session-store₁   4:billing-audit₂ <tspan fill="{t["title_fg"]}">{esc(active_pulse)}</tspan>   5:release-gate₁</text>',
    ]
    if sync_badge:
        lines.extend([
            f'    <rect x="988" y="656" width="84" height="20" rx="3" fill="{t["sync_badge_bg"]}"/>',
            f'    <text x="1030" y="670" text-anchor="middle" font-family="{MONO}" font-size="11.8" font-weight="700" fill="{t["sync_badge_fg"]}">{esc(sync_badge)}</text>',
        ])
    lines.extend([
        f'    <text x="1170" y="670" text-anchor="end" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">{esc(clock)}</text>',
        f'    <text x="94" y="694" font-family="{MONO}" font-size="12.2" fill="{t["fg_muted"]}">6:contract-tests₂   7:doc-sync₁   8:perf-trace₁</text>',
        f'    <text x="1170" y="694" text-anchor="end" font-family="{MONO}" font-size="11.5" fill="{t["fg_dim"]}">{esc(right_note)}</text>',
    ])
    return lines


def render_workstation_svg(
    theme: str,
    *,
    show_popup: bool = True,
    show_sync: bool = True,
    step_badge: str = "",
    active_pulse: str = "▓",
    claude_extra_lines: list[tuple[str, str]] | None = None,
    codex_status_line: str = "  Waiting for synchronized prompt input...",
    agy_lines: list[tuple[str, str]] | None = None,
) -> str:
    t = THEMES[theme]
    out = window_shell_open(
        theme,
        "Ghostty — tmux · work · 1:payment-core (ai cxa --layout main-left)",
        f"aipane Ghostty and tmux multi-agent workstation overview ({theme} theme)",
        step_badge=step_badge,
    )

    # Left & right pane backgrounds
    out.extend([
        f'    <rect x="16" y="54" width="588" height="598" fill="{t["win_bg"]}"/>',
        f'    <rect x="604" y="54" width="580" height="598" fill="{t["win_bg_alt"]}"/>',
        # Pane 1 top bar
        f'    <rect x="16" y="54" width="588" height="26" fill="{t["chrome_bg"]}"/>',
        f'    <rect x="26" y="58" width="84" height="18" rx="3" fill="{t["active_pill_bg"]}"/>',
        f'    <text x="34" y="71" font-family="{MONO}" font-size="11.5" font-weight="700" fill="{t["active_pill_fg"]}">1 ● ● ●</text>',
    ])
    if show_sync:
        out.append(
            f'    <text x="120" y="71" font-family="{MONO}" font-size="11.5" font-weight="700" fill="{t["sync_red"]}">▶ ▶ ▶</text>'
        )
        pane1_title_x = 170
    else:
        pane1_title_x = 122
    out.extend([
        f'    <text x="{pane1_title_x}" y="71" font-family="{MONO}" font-size="12" font-weight="600" fill="{t["fg"]}">claude — ~/work/payment-core</text>',
        f'    <line x1="16" y1="80" x2="604" y2="80" stroke="{t["divider_active"]}" stroke-width="2"/>',
        # Pane 2 top bar
        f'    <rect x="604" y="54" width="580" height="26" fill="{t["chrome_bg"]}"/>',
        f'    <text x="618" y="71" font-family="{MONO}" font-size="12" font-weight="600" fill="{t["fg_muted"]}">2</text>',
    ])
    if show_sync:
        out.append(
            f'    <text x="634" y="71" font-family="{MONO}" font-size="11.5" font-weight="700" fill="{t["sync_red"]}">▶ ▶ ▶</text>'
        )
        pane2_title_x = 684
    else:
        pane2_title_x = 636
    out.extend([
        f'    <text x="{pane2_title_x}" y="71" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">codex — ~/work/payment-core</text>',
        f'    <line x1="604" y1="80" x2="1184" y2="80" stroke="{t["divider"]}" stroke-width="1.5"/>',
        # Pane 3 top bar
        f'    <rect x="604" y="330" width="580" height="26" fill="{t["chrome_bg"]}"/>' if not show_popup else f'    <rect x="604" y="222" width="580" height="26" fill="{t["chrome_bg"]}"/>',
    ])
    pane3_top = 330 if not show_popup else 222
    out.extend([
        f'    <text x="618" y="{pane3_top + 17}" font-family="{MONO}" font-size="12" font-weight="600" fill="{t["fg_muted"]}">3</text>',
        f'    <text x="636" y="{pane3_top + 17}" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">agy — ~/work/payment-core</text>',
        f'    <line x1="604" y1="{pane3_top}" x2="1184" y2="{pane3_top}" stroke="{t["divider"]}" stroke-width="2"/>',
        f'    <line x1="604" y1="{pane3_top + 26}" x2="1184" y2="{pane3_top + 26}" stroke="{t["divider"]}" stroke-width="1.5"/>',
        f'    <line x1="604" y1="54" x2="604" y2="652" stroke="{t["divider_active"]}" stroke-width="2"/>',
        # Pane 1 content
        f'    <text x="34" y="104" font-family="{MONO}" font-size="13" fill="{t["fg_muted"]}"><tspan fill="{t["accent_green"]}" font-weight="700">$</tspan> ai cxa --layout main-left</text>',
        f'    <text x="34" y="130" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["accent_orange"]}">Claude Code</text>',
        f'    <text x="130" y="130" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">session 8f4a2c19 · ~/work/payment-core</text>',
        f'    <text x="34" y="156" font-family="{MONO}" font-size="12.5" fill="{t["fg"]}">● Mapped outbox state transitions (PENDING → SEALED → COMMITTED)</text>',
        f'    <text x="34" y="178" font-family="{MONO}" font-size="12.5" fill="{t["fg_muted"]}">  Updated src/idempotency/fence.py (+42 -11) · prevents replay</text>',
        f'    <text x="34" y="200" font-family="{MONO}" font-size="12.5" fill="{t["fg_muted"]}">  {"Broadcast group active on panes 1 &amp; 2 (pane 3 excluded)" if show_sync else "3 panes orchestrated in main-left layout (pane 1 focused)"}</text>',
        f'    <rect x="30" y="218" width="558" height="28" rx="5" fill="{t["prompt_bg"]}"/>',
        f'    <text x="40" y="237" font-family="{MONO}" font-size="12.5" fill="{t["fg"]}"><tspan fill="{t["accent_blue"]}" font-weight="700">❯</tspan> Cross-check HTTP 409 retry race with <tspan fill="{t["accent_cyan"]}" font-weight="600">codex:019a8c3e</tspan></text>',
    ])

    if not show_popup and claude_extra_lines:
        y = 276
        for color_key, txt in claude_extra_lines:
            out.append(
                f'    <text x="34" y="{y}" font-family="{MONO}" font-size="12.2" fill="{t[color_key]}">{esc(txt)}</text>'
            )
            y += 24

    out.extend([
        f'    <text x="34" y="614" font-family="{MONO}" font-size="12" fill="{t["fg_dim"]}">  [aipane] activity: busy · recovery snapshot sealed (v2 sha256)</text>',
        f'    <text x="34" y="636" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">  Cmd+Opt+P sessions · Cmd+Opt+I broadcast · Cmd+I rename window</text>',
        # Pane 2 content
        f'    <text x="622" y="104" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["accent_cyan"]}">Codex CLI</text>',
        f'    <text x="702" y="104" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">session 019a8c3e · full-auto</text>',
        f'    <text x="622" y="129" font-family="{MONO}" font-size="12.5" fill="{t["fg"]}">● Verify singleflight vs HTTP 409 retry race</text>',
        f'    <text x="622" y="152" font-family="{MONO}" font-size="12" fill="{t["accent_green"]}">✓ pytest tests/test_idempotency.py (14 passed in 0.41s)</text>',
        f'    <text x="622" y="175" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">  Confirmed lease token rejects stale writer replay</text>',
        f'    <text x="622" y="198" font-family="{MONO}" font-size="12" fill="{t["fg_dim"]}">{esc(codex_status_line)}</text>',
    ])

    if not show_popup:
        # Show extra lines in Pane 2 before y=330
        out.extend([
            f'    <rect x="618" y="218" width="550" height="28" rx="5" fill="{t["prompt_bg"]}"/>',
            f'    <text x="628" y="237" font-family="{MONO}" font-size="12.2" fill="{t["fg"]}"><tspan fill="{t["sync_red"] if show_sync else t["accent_cyan"]}" font-weight="700">{"▶" if show_sync else "❯"}</tspan> {"Cross-check HTTP 409 retry race with claude:8f4a2c19" if show_sync else "Ready · activity hook registered (aipane-activity)"}</text>',
            f'    <text x="622" y="274" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">  {"[broadcast] mirrored from pane 1 · turn active (busy)" if show_sync else "[aipane] root turn bound · subagents isolated"}</text>',
            f'    <text x="622" y="298" font-family="{MONO}" font-size="12" fill="{t["fg_dim"]}">  evidence: rollout tail + hooks agree · state={"busy" if show_sync else "idle"}</text>',
        ])

    # Pane 3 content
    out.extend([
        f'    <text x="622" y="{pane3_top + 50}" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["accent_blue"]}">Antigravity CLI</text>',
        f'    <text x="748" y="{pane3_top + 50}" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">session 803fb017 · independent pane</text>',
    ])
    if not show_popup and agy_lines:
        y = pane3_top + 78
        for color_key, txt in agy_lines:
            out.append(
                f'    <text x="622" y="{y}" font-family="{MONO}" font-size="12.2" fill="{t[color_key]}">{esc(txt)}</text>'
            )
            y += 24
    out.extend([
        f'    <text x="622" y="614" font-family="{MONO}" font-size="12" fill="{t["accent_green"]}">PASS aipane doctor: 16 entrypoints, 0 drift, 0 shadowed</text>',
        f'    <text x="622" y="636" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}"><tspan fill="{t["accent_green"]}" font-weight="700">$</tspan> killmcp --dry-run  <tspan fill="{t["fg_dim"]}"># 2 detached MCP helpers &gt; 5h</tspan></text>',
    ])

    if show_popup:
        # Dim backdrop + Sessions popup with live preview strip at bottom
        out.extend([
            f'    <rect x="16" y="54" width="1168" height="598" fill="{t["overlay_dim"]}"/>',
            '    <g filter="url(#popupShadow)">',
            f'      <rect x="190" y="286" width="820" height="304" rx="8" fill="{t["popup_bg"]}" stroke="{t["popup_border"]}" stroke-width="1.8"/>',
            "    </g>",
            f'    <rect x="492" y="275" width="216" height="22" rx="4" fill="{t["popup_bg"]}"/>',
            f'    <text x="600" y="290" text-anchor="middle" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["accent_blue"]}">Sessions (Cmd+Opt+P)</text>',
            f'    <text x="210" y="318" font-family="{MONO}" font-size="13" font-weight="700" fill="{t["accent_blue"]}">Sessions ❯ <tspan fill="{t["fg"]}" font-weight="500">all live + recent disk</tspan></text>',
            f'    <text x="990" y="318" text-anchor="end" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">5 / 42</text>',
            f'    <text x="210" y="340" font-family="{MONO}" font-size="11.5" fill="{t["fg_muted"]}">Enter inject &lt;agent&gt;:&lt;sid&gt; · Tab multi-select · Ctrl+F raw sid · Ctrl+Y copy · Ctrl+G jump</text>',
            f'    <line x1="204" y1="350" x2="996" y2="350" stroke="{t["win_stroke"]}" stroke-width="1"/>',
            # Selected row 1
            f'    <rect x="202" y="354" width="796" height="30" rx="5" fill="{t["popup_sel_bg"]}"/>',
            f'    <rect x="202" y="354" width="4" height="30" rx="2" fill="{t["accent_blue"]}"/>',
            f'    <text x="220" y="374" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["accent_yellow"]}">★</text>',
            f'    <text x="242" y="374" font-family="{MONO}" font-size="12.2" fill="{t["fg"]}">.2</text>',
            f'    <text x="416" y="374" font-family="{MONO}" font-size="12.2" font-weight="700" fill="{t["accent_cyan"]}">codex</text>',
            f'    <text x="496" y="374" font-family="{MONO}" font-size="12.2" fill="{t["fg"]}">Verify singleflight vs HTTP 409 retry race</text>',
            f'    <text x="988" y="374" text-anchor="end" font-family="{MONO}" font-size="12" fill="{t["fg_dim"]}">019a8c3e</text>',
            # Row 2
            f'    <text x="220" y="406" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["fg_muted"]}">·</text>',
            f'    <text x="242" y="406" font-family="{MONO}" font-size="12.2" fill="{t["fg_muted"]}">.1 (self)</text>',
            f'    <text x="416" y="406" font-family="{MONO}" font-size="12.2" font-weight="700" fill="{t["accent_orange"]}">claude</text>',
            f'    <text x="496" y="406" font-family="{MONO}" font-size="12.2" fill="{t["fg"]}">Refactor payment idempotency state machine</text>',
            f'    <text x="988" y="406" text-anchor="end" font-family="{MONO}" font-size="12" fill="{t["fg_dim"]}">8f4a2c19</text>',
            # Row 3
            f'    <text x="220" y="438" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["accent_green"]}">●</text>',
            f'    <text x="242" y="438" font-family="{MONO}" font-size="12.2" fill="{t["fg_muted"]}">2.1 [mcp-gateway]</text>',
            f'    <text x="416" y="438" font-family="{MONO}" font-size="12.2" font-weight="700" fill="{t["accent_blue"]}">agy</text>',
            f'    <text x="496" y="438" font-family="{MONO}" font-size="12.2" fill="{t["fg"]}">Audit MCP stdio daemon idle shutdown</text>',
            f'    <text x="988" y="438" text-anchor="end" font-family="{MONO}" font-size="12" fill="{t["fg_dim"]}">803fb017</text>',
            # Row 4
            f'    <text x="220" y="470" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["accent_green"]}">●</text>',
            f'    <text x="242" y="470" font-family="{MONO}" font-size="12.2" fill="{t["fg_muted"]}">4.2 [billing-audit]</text>',
            f'    <text x="416" y="470" font-family="{MONO}" font-size="12.2" font-weight="700" fill="{t["accent_purple"]}">dsh</text>',
            f'    <text x="496" y="470" font-family="{MONO}" font-size="12.2" fill="{t["fg"]}">Reconcile ledger outbox sequence gaps</text>',
            f'    <text x="988" y="470" text-anchor="end" font-family="{MONO}" font-size="12" fill="{t["fg_dim"]}">6c19e4a1</text>',
            # Row 5
            f'    <text x="220" y="502" font-family="{MONO}" font-size="12.5" font-weight="700" fill="{t["fg_muted"]}">○</text>',
            f'    <text x="242" y="502" font-family="{MONO}" font-size="12.2" fill="{t["fg_muted"]}">18m ago</text>',
            f'    <text x="416" y="502" font-family="{MONO}" font-size="12.2" font-weight="700" fill="{t["accent_green"]}">grok</text>',
            f'    <text x="496" y="502" font-family="{MONO}" font-size="12.2" fill="{t["fg"]}">Compare Redis Lua CAS vs PostgreSQL lease</text>',
            f'    <text x="988" y="502" text-anchor="end" font-family="{MONO}" font-size="12" fill="{t["fg_dim"]}">4d91be02</text>',
            # Live preview footer inside popup (matching bin/tmux-session-picker)
            f'    <rect x="202" y="520" width="796" height="58" rx="5" fill="{t["popup_preview_bg"]}" stroke="{t["win_stroke"]}" stroke-width="1"/>',
            f'    <text x="216" y="542" font-family="{MONO}" font-size="11.8" font-weight="700" fill="{t["accent_cyan"]}">Preview · codex:019a8c3e <tspan fill="{t["fg_muted"]}" font-weight="400">· live pane .2 · ~/work/payment-core · busy=false</tspan></text>',
            f'    <text x="216" y="564" font-family="{MONO}" font-size="11.8" fill="{t["fg_muted"]}"><tspan fill="{t["accent_green"]}" font-weight="700">✓</tspan> pytest tests/test_idempotency.py (14 passed) · Confirmed lease token rejects stale replay</text>',
        ])

    out.extend(status_bar(theme, active_pulse=active_pulse, sync_badge="SYNC 2/3" if show_sync else ""))
    out.extend(["  </g>", "</svg>"])
    svg = "\n".join(out) + "\n"
    assert_synthetic(svg)
    return svg


def render_cli_scene_svg(
    theme: str,
    title: str,
    step_badge: str,
    body_lines: list[tuple[int, str]],
    *,
    active_pulse: str = "▓",
    sync_badge: str = "",
    status_note: str = "tmux-window-wrap · subscript agent count + live activity",
) -> str:
    """Render a full-pane terminal command scene inside the same Ghostty + tmux frame."""
    t = THEMES[theme]
    out = window_shell_open(theme, title, f"aipane demo: {step_badge}", step_badge=step_badge)
    out.extend([
        f'    <rect x="16" y="54" width="1168" height="598" fill="{t["win_bg"]}"/>',
        # Single full-width pane top bar
        f'    <rect x="16" y="54" width="1168" height="26" fill="{t["chrome_bg"]}"/>',
        f'    <rect x="26" y="58" width="84" height="18" rx="3" fill="{t["active_pill_bg"]}"/>',
        f'    <text x="34" y="71" font-family="{MONO}" font-size="11.5" font-weight="700" fill="{t["active_pill_fg"]}">1 ● ● ●</text>',
        f'    <text x="122" y="71" font-family="{MONO}" font-size="12" font-weight="600" fill="{t["fg"]}">zsh — ~/work/payment-core</text>',
        f'    <line x1="16" y1="80" x2="1184" y2="80" stroke="{t["divider_active"]}" stroke-width="2"/>',
    ])
    for y, markup in body_lines:
        out.append(
            f'    <text x="36" y="{y}" font-family="{MONO}" font-size="13" fill="{t["fg"]}" xml:space="preserve">{markup}</text>'
        )
    out.extend(status_bar(theme, active_pulse=active_pulse, sync_badge=sync_badge, right_note=status_note))
    out.extend(["  </g>", "</svg>"])
    svg = "\n".join(out) + "\n"
    assert_synthetic(svg)
    return svg


def render_sessions_find_frame(theme: str = "dark") -> str:
    t = THEMES[theme]
    G, C, O, B, P, M, D, F = (
        t["accent_green"],
        t["accent_cyan"],
        t["accent_orange"],
        t["accent_blue"],
        t["accent_purple"],
        t["fg_muted"],
        t["fg_dim"],
        t["fg"],
    )
    lines = [
        (114, f'<tspan fill="{G}" font-weight="700">$</tspan> aipane-sessions find <tspan fill="{O}">"singleflight"</tspan> --days 7'),
        (142, f'<tspan fill="{D}"># Zero background indexer — time-pruned ripgrep + streaming zstd across 7 CLIs</tspan>'),
        (170, f'<tspan fill="{M}">{{</tspan>'),
        (194, f'  <tspan fill="{B}">"command"</tspan>: <tspan fill="{G}">"find"</tspan>, <tspan fill="{B}">"pattern"</tspan>: <tspan fill="{G}">"singleflight"</tspan>, <tspan fill="{B}">"count"</tspan>: <tspan fill="{O}">4</tspan>,'),
        (218, f'  <tspan fill="{B}">"scanned_scope"</tspan>: {{ <tspan fill="{B}">"agents"</tspan>: [<tspan fill="{G}">"claude"</tspan>,<tspan fill="{G}">"codex"</tspan>,<tspan fill="{G}">"dsh"</tspan>,<tspan fill="{G}">"grok"</tspan>,<tspan fill="{G}">"pi"</tspan>,<tspan fill="{G}">"kimi"</tspan>,<tspan fill="{G}">"agy"</tspan>],'),
        (242, f'                     <tspan fill="{B}">"days"</tspan>: <tspan fill="{O}">7</tspan>, <tspan fill="{B}">"scanned_files"</tspan>: <tspan fill="{O}">38</tspan>, <tspan fill="{B}">"skipped_cold_files"</tspan>: <tspan fill="{O}">186</tspan>, <tspan fill="{B}">"elapsed_ms"</tspan>: <tspan fill="{G}" font-weight="700">42</tspan> }},'),
        (266, f'  <tspan fill="{B}">"hits"</tspan>: ['),
        (292, f'    {{ <tspan fill="{B}">"agent"</tspan>: <tspan fill="{C}" font-weight="700">"codex"</tspan>,  <tspan fill="{B}">"session_id"</tspan>: <tspan fill="{F}">"019a8c3e"</tspan>, <tspan fill="{B}">"mtime"</tspan>: <tspan fill="{M}">"2026-11-30T17:02"</tspan>,'),
        (316, f'      <tspan fill="{B}">"snippet"</tspan>: <tspan fill="{F}">"Verify singleflight vs HTTP 409 retry race — 14 passed"</tspan> }},'),
        (344, f'    {{ <tspan fill="{B}">"agent"</tspan>: <tspan fill="{O}" font-weight="700">"claude"</tspan>, <tspan fill="{B}">"session_id"</tspan>: <tspan fill="{F}">"8f4a2c19"</tspan>, <tspan fill="{B}">"mtime"</tspan>: <tspan fill="{M}">"2026-11-30T16:58"</tspan>,'),
        (368, f'      <tspan fill="{B}">"snippet"</tspan>: <tspan fill="{F}">"Fence concurrent retry with singleflight lease token"</tspan> }},'),
        (396, f'    {{ <tspan fill="{B}">"agent"</tspan>: <tspan fill="{P}" font-weight="700">"dsh"</tspan>,    <tspan fill="{B}">"session_id"</tspan>: <tspan fill="{F}">"6c19e4a1"</tspan>, <tspan fill="{B}">"mtime"</tspan>: <tspan fill="{M}">"2026-11-30T15:14"</tspan>,'),
        (420, f'      <tspan fill="{B}">"snippet"</tspan>: <tspan fill="{F}">"Outbox replay guard uses singleflight key per tenant"</tspan> }},'),
        (448, f'    {{ <tspan fill="{B}">"agent"</tspan>: <tspan fill="{G}" font-weight="700">"grok"</tspan>,   <tspan fill="{B}">"session_id"</tspan>: <tspan fill="{F}">"4d91be02"</tspan>, <tspan fill="{B}">"mtime"</tspan>: <tspan fill="{M}">"2026-11-29T19:40"</tspan>,'),
        (472, f'      <tspan fill="{B}">"snippet"</tspan>: <tspan fill="{F}">"Compare Redis Lua CAS vs singleflight PostgreSQL lease"</tspan> }}'),
        (496, f'  ]'),
        (520, f'<tspan fill="{M}">}}</tspan>'),
        (560, f'<tspan fill="{G}" font-weight="700">$</tspan> aipane-sessions read <tspan fill="{C}">codex:019a8c3e</tspan> --view timeline --max-events 12'),
        (588, f'<tspan fill="{G}">✓</tspan> <tspan fill="{F}">Loaded 2 rollout segments (rolled-back branch pruned) · ready for cross-agent handoff</tspan>'),
        (616, f'<tspan fill="{D}">Tip: press Cmd+Opt+P in any tmux pane to pick &amp; inject &lt;agent&gt;:&lt;sid&gt; interactively</tspan>'),
    ]
    return render_cli_scene_svg(
        theme,
        "Ghostty — tmux · work · aipane-sessions (zero-index lookup across 7 AI CLIs)",
        "3/6 · aipane-sessions find · Zero-index search",
        lines,
        active_pulse="▒",
        status_note="aipane-sessions · zero daemon · 42 ms across 7 AI CLIs",
    )


def render_ai_restart_frame(theme: str = "dark") -> str:
    t = THEMES[theme]
    G, C, O, B, R, Y, M, D, F = (
        t["accent_green"],
        t["accent_cyan"],
        t["accent_orange"],
        t["accent_blue"],
        t["accent_red"],
        t["accent_yellow"],
        t["fg_muted"],
        t["fg_dim"],
        t["fg"],
    )
    lines = [
        (112, f'<tspan fill="{G}" font-weight="700">$</tspan> ai-restart --dry-run'),
        (140, f'<tspan fill="{F}" font-weight="700">AI panes to restart:</tspan>'),
        (166, f'  <tspan fill="{B}">work:1.1</tspan>             <tspan fill="{O}">claude</tspan>    <tspan fill="{G}">idle</tspan>     <tspan fill="{M}">~/work/payment-core</tspan>'),
        (190, f'  <tspan fill="{B}">work:1.2</tspan>             <tspan fill="{C}">codex</tspan>     <tspan fill="{G}">idle</tspan>     <tspan fill="{M}">~/work/payment-core</tspan>'),
        (214, f'  <tspan fill="{B}">work:1.3</tspan>             <tspan fill="{B}">agy</tspan>       <tspan fill="{R}" font-weight="700">BUSY</tspan>     <tspan fill="{M}">~/work/payment-core</tspan>'),
        (244, f'<tspan fill="{Y}">⚠</tspan> <tspan fill="{R}">Guard:</tspan> <tspan fill="{F}">unsafe AI pane state: work:1.3 (BUSY); waits for idle unless --force</tspan>'),
        (268, f'<tspan fill="{D}">Dry run: snapshot refreshed; no panes were restarted.</tspan>'),
        (312, f'<tspan fill="{D}"># 12s later — agy finishes its turn (evidence-backed state: busy → idle)</tspan>'),
        (342, f'<tspan fill="{G}" font-weight="700">$</tspan> ai-restart'),
        (370, f'<tspan fill="{F}" font-weight="700">AI panes to restart:</tspan>  <tspan fill="{G}">work:1.1 claude idle</tspan> · <tspan fill="{G}">work:1.2 codex idle</tspan> · <tspan fill="{G}">work:1.3 agy idle</tspan>'),
        (398, f'<tspan fill="{F}">Restart and resume 3 AI pane(s)? [y/N]</tspan> <tspan fill="{G}" font-weight="700">y</tspan>'),
        (430, f'  <tspan fill="{B}">[1/4]</tspan> Sealed plan <tspan fill="{C}">version=2</tspan> · sha256 <tspan fill="{M}">9c4e7a1fb20d…83e1</tspan> (pane + socket guards locked)'),
        (456, f'  <tspan fill="{B}">[2/4]</tspan> Verified single-writer session ownership (0 duplicate writers detected)'),
        (482, f'  <tspan fill="{B}">[3/4]</tspan> Persisted pending-intent ledger → <tspan fill="{M}">restore-pending.json</tspan> before pane replacement'),
        (508, f'  <tspan fill="{B}">[4/4]</tspan> <tspan fill="{C}">aipane-restore-executor</tspan> replaced &amp; verified 3/3 panes in place:'),
        (536, f'        <tspan fill="{G}" font-weight="700">✓</tspan> work:1.1  claude  resumed <tspan fill="{O}">8f4a2c19</tspan>  <tspan fill="{D}">(status=verified)</tspan>'),
        (560, f'        <tspan fill="{G}" font-weight="700">✓</tspan> work:1.2  codex   resumed <tspan fill="{C}">019a8c3e</tspan>  <tspan fill="{D}">(status=verified)</tspan>'),
        (584, f'        <tspan fill="{G}" font-weight="700">✓</tspan> work:1.3  agy     resumed <tspan fill="{B}">803fb017</tspan>  <tspan fill="{D}">(status=verified)</tspan>'),
        (618, f'<tspan fill="{D}">Runtime rollback ready: aipane-release rollback (immutable current/previous snapshots)</tspan>'),
    ]
    return render_cli_scene_svg(
        theme,
        "Ghostty — tmux · work · ai-restart (sealed v2 plan & verified in-place recovery)",
        "5/6 · ai-restart · Crash-safe verified resume",
        lines,
        active_pulse="░",
        status_note="ai-restart · v2 sha256 sealed plan · single-writer guard",
    )


def render_hygiene_doctor_frame(theme: str = "light") -> str:
    t = THEMES[theme]
    G, C, O, B, Y, M, D, F = (
        t["accent_green"],
        t["accent_cyan"],
        t["accent_orange"],
        t["accent_blue"],
        t["accent_yellow"],
        t["fg_muted"],
        t["fg_dim"],
        t["fg"],
    )
    lines = [
        (112, f'<tspan fill="{G}" font-weight="700">$</tspan> killmcp --dry-run'),
        (140, f'<tspan fill="{M}">[dry-run]</tspan> mode=mcp  max_age=21600s  orphan_age=900s  session_age=18000s'),
        (166, f'  <tspan fill="{Y}" font-weight="700">WOULD KILL</tspan> pid=41802  age=6h14m  <tspan fill="{F}">detached playwright-mcp --stdio (ppid=1)</tspan>'),
        (190, f'  <tspan fill="{Y}" font-weight="700">WOULD KILL</tspan> pid=41915  age=5h42m  <tspan fill="{F}">stale mcp-server-sqlite (expired tmux session)</tspan>'),
        (214, f'  <tspan fill="{G}">KEEP</tspan>       pid=58210  age=12m    <tspan fill="{M}">active chrome-devtools-mcp (pane work:1.1)</tspan>'),
        (254, f'<tspan fill="{G}" font-weight="700">$</tspan> killrod --dry-run'),
        (282, f'  <tspan fill="{Y}" font-weight="700">WOULD KILL</tspan> pid=39410  age=3h08m  <tspan fill="{F}">ms-playwright/chromium/chrome-headless-shell</tspan>'),
        (324, f'<tspan fill="{G}" font-weight="700">$</tspan> aipane-doctor'),
        (352, f'  <tspan fill="{G}" font-weight="700">OK</tspan>   ~/.local/bin/aipane-doctor       → ~/.aipane/bin/aipane-doctor'),
        (376, f'  <tspan fill="{G}" font-weight="700">OK</tspan>   ~/.local/bin/aipane-sessions     → ~/.aipane/bin/aipane-sessions'),
        (400, f'  <tspan fill="{G}" font-weight="700">OK</tspan>   ~/.local/bin/aipane-activity     → ~/.aipane/bin/aipane-activity'),
        (424, f'  <tspan fill="{G}" font-weight="700">OK</tspan>   ~/.local/bin/tmux-window-wrap    → ~/.aipane/bin/tmux-window-wrap'),
        (448, f'  <tspan fill="{G}" font-weight="700">OK</tspan>   ~/.local/bin/ai-restart          → validated runtime current/bin/ai-restart'),
        (472, f'  <tspan fill="{G}" font-weight="700">OK</tspan>   hooks verified: <tspan fill="{O}">claude</tspan> · <tspan fill="{C}">codex</tspan> · <tspan fill="{B}">agy</tspan> · <tspan fill="{G}">grok</tspan> · kimi · dsh · pi'),
        (506, f'<tspan fill="{G}" font-weight="700">PASS aipane doctor: 16 entrypoints, 0 drift, 0 shadowed</tspan>'),
        (556, f'<tspan fill="{G}" font-weight="700">$</tspan> npx skills add Async23/aipane --skill aipane-cold-critique'),
        (584, f'<tspan fill="{G}">✓</tspan> <tspan fill="{F}">Installed standalone workflow skill (7 cross-OS Chinese skills, zero tmux setup)</tspan>'),
        (616, f'<tspan fill="{D}">Dual-theme workstation · adopt progressively from standalone skills to full Ghostty + tmux</tspan>'),
    ]
    return render_cli_scene_svg(
        theme,
        "Ghostty — tmux · work · hygiene & health audit (Light Theme)",
        "6/6 · killmcp & aipane-doctor · Light / Dark",
        lines,
        active_pulse="▓",
        sync_badge="SYNC 2/3",
        status_note="install.sh --dry-run · aipane-doctor · 100% opt-in",
    )


def render_architecture_svg(theme: str) -> str:
    """Render a crisp dual-theme systems architecture diagram (1200x572)."""
    t = THEMES[theme]
    agents = [
        ("Claude Code", "c", t["accent_orange"]),
        ("Codex CLI", "x", t["accent_cyan"]),
        ("dsh-TUI", "d", t["accent_purple"]),
        ("Grok CLI", "g", t["accent_green"]),
        ("Pi", "p", t["accent_yellow"]),
        ("Kimi Code", "k", t["accent_cyan"]),
        ("Antigravity", "a", t["accent_blue"]),
    ]

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 572" width="1200" height="572" role="img" aria-label="aipane multi-agent systems architecture ({theme} theme)">',
        "  <defs>",
        f'    <marker id="arrowHead" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">',
        f'      <path d="M 0 1 L 9 5 L 0 9 z" fill="{t["arrow"]}"/>',
        "    </marker>",
        "  </defs>",
        # Background canvas
        f'  <rect width="1200" height="572" rx="14" fill="{t["outer_bg"]}"/>',
        f'  <rect x="16" y="16" width="1168" height="540" rx="10" fill="{t["win_bg"]}" stroke="{t["win_stroke"]}" stroke-width="1.5"/>',
        # Header
        f'  <text x="40" y="50" font-family="{SANS}" font-size="16" font-weight="700" fill="{t["fg"]}">aipane Systems Architecture</text>',
        f'  <text x="1160" y="50" text-anchor="end" font-family="{MONO}" font-size="12" fill="{t["fg_muted"]}">stateful multi-CLI orchestration · evidence-backed activity · crash-safe recovery</text>',
        f'  <line x1="40" y1="64" x2="1160" y2="64" stroke="{t["divider"]}" stroke-width="1"/>',
        # TIER 1: 7 AI Coding CLIs
        f'  <rect x="40" y="80" width="1120" height="84" fill="{t["card_bg"]}" stroke="{t["card_stroke"]}" stroke-width="1.3"/>',
        f'  <text x="56" y="102" font-family="{MONO}" font-size="11.5" font-weight="700" fill="{t["accent_blue"]}">LAYER 1 · 7 HETEROGENEOUS AI CODING CLIs</text>',
        f'  <text x="1144" y="102" text-anchor="end" font-family="{MONO}" font-size="11" fill="{t["fg_dim"]}">single-character tool keys for `ai &lt;tools_string&gt;`</text>',
    ]

    # 7 agent chips evenly distributed across x=56..1144 (width=1088, 7 chips of 144px + 6 gaps of 13.33px)
    chip_w = 144
    chip_gap = 13.33
    for i, (name, key, accent) in enumerate(agents):
        cx = 56 + i * (chip_w + chip_gap)
        out.extend([
            f'  <rect x="{cx:.1f}" y="114" width="{chip_w}" height="36" fill="{t["chip_bg"]}" stroke="{t["chip_stroke"]}" stroke-width="1"/>',
            f'  <rect x="{cx:.1f}" y="114" width="4" height="36" fill="{accent}"/>',
            f'  <text x="{cx + 14:.1f}" y="137" font-family="{SANS}" font-size="12.5" font-weight="600" fill="{t["fg"]}">{esc(name)}</text>',
            f'  <rect x="{cx + chip_w - 28:.1f}" y="122" width="20" height="20" fill="{t["subcard_bg"]}" stroke="{t["chip_stroke"]}" stroke-width="1"/>',
            f'  <text x="{cx + chip_w - 18:.1f}" y="136" text-anchor="middle" font-family="{MONO}" font-size="11.5" font-weight="700" fill="{accent}">{esc(key)}</text>',
        ])

    # Connector Layer 1 -> Layer 2
    out.extend([
        f'  <line x1="600" y1="164" x2="600" y2="194" stroke="{t["arrow"]}" stroke-width="1.8" marker-end="url(#arrowHead)"/>',
        f'  <text x="614" y="184" font-family="{MONO}" font-size="11" fill="{t["fg_muted"]}">lifecycle hooks, plugin events &amp; native transcripts</text>',
    ])

    # TIER 2: Lifecycle & Evidence Layer
    out.extend([
        f'  <rect x="40" y="198" width="1120" height="106" fill="{t["card_bg"]}" stroke="{t["divider_active"]}" stroke-width="1.5"/>',
        f'  <text x="56" y="220" font-family="{MONO}" font-size="11.5" font-weight="700" fill="{t["accent_blue"]}">LAYER 2 · LIFECYCLE &amp; RUNTIME EVIDENCE ADAPTERS (integrations/ + lib/agent_activity.py)</text>',
        # Left inner card: Fast tmux UI projection
        f'  <rect x="56" y="232" width="528" height="58" fill="{t["subcard_bg"]}" stroke="{t["card_stroke"]}" stroke-width="1"/>',
        f'  <text x="72" y="254" font-family="{SANS}" font-size="13" font-weight="700" fill="{t["accent_cyan"]}">Fast tmux UI Projection</text>',
        f'  <text x="72" y="275" font-family="{MONO}" font-size="11.5" fill="{t["fg_muted"]}">aipane-activity report busy|idle · sub-100ms status pulse</text>',
        # Middle separator label
        f'  <text x="600" y="266" text-anchor="middle" font-family="{MONO}" font-size="13" font-weight="700" fill="{t["fg_dim"]}">≠</text>',
        # Right inner card: Authoritative runtime evidence
        f'  <rect x="616" y="232" width="528" height="58" fill="{t["subcard_bg"]}" stroke="{t["card_stroke"]}" stroke-width="1"/>',
        f'  <text x="632" y="254" font-family="{SANS}" font-size="13" font-weight="700" fill="{t["accent_green"]}">Authoritative Runtime Evidence</text>',
        f'  <text x="632" y="275" font-family="{MONO}" font-size="11.5" fill="{t["fg_muted"]}">reconciles registry/rollout → busy | idle | unknown (never guesses idle)</text>',
    ])

    # Connector bus Layer 2 -> Layer 3 (4 pillars)
    pillar_centers = [173, 458, 742, 1027]
    out.extend([
        f'  <line x1="600" y1="304" x2="600" y2="322" stroke="{t["arrow"]}" stroke-width="1.8"/>',
        f'  <line x1="{pillar_centers[0]}" y1="322" x2="{pillar_centers[-1]}" y2="322" stroke="{t["arrow"]}" stroke-width="1.8"/>',
    ])
    for cx in pillar_centers:
        out.append(
            f'  <line x1="{cx}" y1="322" x2="{cx}" y2="344" stroke="{t["arrow"]}" stroke-width="1.8" marker-end="url(#arrowHead)"/>'
        )

    # TIER 3: 4 Core Pillars (width=266 each, gap=18.67, span x=40..1160)
    pillars = [
        (
            "Orchestration & Workstation",
            "ai · conf/ · tmux-*",
            t["accent_blue"],
            [
                "Multi-pane layouts (auto / main-left)",
                "Ghostty Cmd chord bridge (opt-in)",
                "Wrapped multi-line window tabs",
                "Per-pane SYNC subset broadcast",
                "Spatial session copy & zoom nav",
            ],
        ),
        (
            "Crash-Safe Recovery",
            "ai-restart · recovery_plan.py",
            t["accent_orange"],
            [
                "Versioned v2 SHA-256 sealed plan",
                "Pane & socket identity guards",
                "Single-writer conflict detection",
                "Persistent restore-pending ledger",
                "Atomic aipane-release rollback",
            ],
        ),
        (
            "Zero-Index Session Lookup",
            "aipane-sessions · Cmd+Opt+P",
            t["accent_cyan"],
            [
                "list / find / read / yank CLI",
                "Time-pruned ripgrep + zstd scan",
                "Interactive fzf live+disk picker",
                "Cross-agent timeline & export",
                "Zero background indexer daemon",
            ],
        ),
        (
            "Hygiene & Agent Skills",
            "killmcp · killrod · skills/",
            t["accent_green"],
            [
                "Dry-run & age-gated MCP cleanup",
                "Rod & Playwright browser cleanup",
                "aipane-doctor wiring drift audit",
                "8 Chinese aipane-* Agent Skills",
                "7 standalone cross-OS workflows",
            ],
        ),
    ]

    card_w = 266
    card_gap = 18.67
    for idx, (heading, sub, accent, bullets) in enumerate(pillars):
        x = 40 + idx * (card_w + card_gap)
        out.extend([
            f'  <rect x="{x:.1f}" y="348" width="{card_w}" height="188" fill="{t["card_bg"]}" stroke="{t["card_stroke"]}" stroke-width="1.3"/>',
            f'  <rect x="{x:.1f}" y="348" width="{card_w}" height="4" fill="{accent}"/>',
            f'  <text x="{x + 16:.1f}" y="376" font-family="{SANS}" font-size="14" font-weight="700" fill="{t["fg"]}">{esc(heading)}</text>',
            f'  <text x="{x + 16:.1f}" y="396" font-family="{MONO}" font-size="11.2" font-weight="600" fill="{accent}">{esc(sub)}</text>',
            f'  <line x1="{x + 16:.1f}" y1="408" x2="{x + card_w - 16:.1f}" y2="408" stroke="{t["divider"]}" stroke-width="1"/>',
        ])
        by = 430
        for bullet in bullets:
            out.append(
                f'  <text x="{x + 16:.1f}" y="{by}" font-family="{SANS}" font-size="12" fill="{t["fg_muted"]}"><tspan fill="{accent}" font-weight="700">·</tspan> {esc(bullet)}</text>'
            )
            by += 22

    out.append("</svg>")
    svg = "\n".join(out) + "\n"
    assert_synthetic(svg)
    return svg


def build_demo_frames() -> list[tuple[str, float]]:
    """Return [(svg_content, duration_sec), ...] for the 6-act interactive walkthrough GIF."""
    frame1 = render_workstation_svg(
        "dark",
        show_popup=False,
        show_sync=False,
        step_badge="1/6 · ai cxa --layout main-left · Multi-agent tmux",
        active_pulse="░",
        claude_extra_lines=[
            ("accent_green", "✓ Orchestrated 3 panes in 1:payment-core (main-left)"),
            ("fg_muted", "  Pane 1: Claude Code  · session 8f4a2c19 (focused)"),
            ("fg_muted", "  Pane 2: Codex CLI    · session 019a8c3e (ready)"),
            ("fg_muted", "  Pane 3: Antigravity  · session 803fb017 (ready)"),
            ("fg_dim", "  All session bindings recorded for deterministic recovery"),
        ],
        codex_status_line="  Session bound · waiting for task prompt...",
        agy_lines=[
            ("fg", "● Auditing MCP stdio daemon shutdown hooks"),
            ("fg_muted", "  Checking idle timer in src/daemon/lifecycle.ts"),
            ("accent_green", "✓ No leaked child processes across 4 test runs"),
        ],
    )

    frame2 = render_workstation_svg(
        "dark",
        show_popup=False,
        show_sync=True,
        step_badge="2/6 · Agent Activity + SYNC 2/3 · Per-pane broadcast",
        active_pulse="▓",
        claude_extra_lines=[
            ("accent_yellow", "★ Broadcast subset active: panes 1 & 2 linked (pane 3 excluded)"),
            ("fg_muted", "  Input typed in Pane 1 mirrors live to Pane 2 (▶ ▶ ▶)"),
            ("accent_cyan", "● Checking HTTP 409 retry path against idempotency fence..."),
            ("fg_muted", "  Window bar wraps to 2 rows with subscript agent counts & pulse"),
            ("fg_dim", "  Toggle with Cmd+Opt+I · numeric subset pick with prefix+I"),
        ],
        codex_status_line="  Broadcast active · running parallel verification...",
        agy_lines=[
            ("fg", "● Auditing MCP stdio daemon shutdown hooks"),
            ("fg_muted", "  Unaffected by panes 1 & 2 broadcast group"),
            ("accent_green", "✓ Independent pane continues cleanly without interference"),
        ],
    )

    frame3 = render_sessions_find_frame("dark")

    frame4 = render_workstation_svg(
        "dark",
        show_popup=True,
        show_sync=True,
        step_badge="4/6 · Cmd+Opt+P · Live + disk session picker",
        active_pulse="▓",
    )

    frame5 = render_ai_restart_frame("dark")
    frame6 = render_hygiene_doctor_frame("light")

    return [
        (frame1, 2.1),
        (frame2, 2.2),
        (frame3, 2.5),
        (frame4, 2.4),
        (frame5, 2.8),
        (frame6, 2.6),
    ]


def run_cmd(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)


def generate_all(*, qa_dir: Path | None = None) -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)

    static_svgs = {
        "workstation-overview-dark.svg": render_workstation_svg("dark", show_popup=True, show_sync=True),
        "workstation-overview-light.svg": render_workstation_svg("light", show_popup=True, show_sync=True),
        "architecture-dark.svg": render_architecture_svg("dark"),
        "architecture-light.svg": render_architecture_svg("light"),
    }
    for name, content in static_svgs.items():
        (ASSETS_DIR / name).write_text(content, encoding="utf-8")

    for tool in ("rsvg-convert", "magick"):
        if not shutil.which(tool):
            raise SystemExit(f"missing required tool for GIF rendering: {tool}")

    frames = build_demo_frames()
    with tempfile.TemporaryDirectory(prefix="aipane-media-") as tmp:
        tmp_path = Path(tmp)
        png_frames: list[tuple[Path, float]] = []
        for idx, (svg_text, dur) in enumerate(frames, start=1):
            svg_file = tmp_path / f"frame_{idx:02d}.svg"
            png_file = tmp_path / f"frame_{idx:02d}.png"
            svg_file.write_text(svg_text, encoding="utf-8")
            run_cmd(["rsvg-convert", "-w", "1440", "-o", str(png_file), str(svg_file)])
            png_frames.append((png_file, dur))
            if qa_dir is not None:
                qa_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(png_file, qa_dir / f"demo_frame_{idx:02d}.png")

        if qa_dir is not None:
            qa_dir.mkdir(parents=True, exist_ok=True)
            for name in static_svgs:
                svg_path = ASSETS_DIR / name
                run_cmd(["rsvg-convert", "-w", "1400", "-o", str(qa_dir / f"{svg_path.stem}.png"), str(svg_path)])

        gif_path = ASSETS_DIR / "demo.gif"
        magick_cmd = ["magick", "-dispose", "None"]
        for png_file, dur in png_frames:
            ticks = max(10, int(round(dur * 100)))
            magick_cmd.extend(["-delay", str(ticks), str(png_file)])
        magick_cmd.extend([
            "-resize", "1200x",
            "-layers", "OptimizeTransparency",
            "-layers", "Optimize",
            "-loop", "0",
            str(gif_path),
        ])
        run_cmd(magick_cmd)

    print("Generated assets:")
    for name in (*static_svgs.keys(), "demo.gif"):
        p = ASSETS_DIR / name
        print(f"  {p.relative_to(ROOT)} ({p.stat().st_size / 1024:.1f} KB)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qa-dir", type=Path, default=None, help="Optional directory to export QA PNGs")
    args = parser.parse_args()
    generate_all(qa_dir=args.qa_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

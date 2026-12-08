"""Unit and real-PTY tests for the reusable modeless fzf 0.70+ terminal picker."""

from __future__ import annotations

import fcntl
import io
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import tui_picker


STATIC_HARNESS = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import tui_picker

rows = tuple(tui_picker.PickerRow(**item) for item in json.loads(sys.argv[2]))
page = tui_picker.PickerPage(
    header_wide="Model            Meta",
    header_narrow="Model",
    rows=rows,
    default_index=int(sys.argv[3]),
    border_label=" Generic · Pick ",
    subtitle="Choose an entry (v1)",
    subtitle_narrow="Choose (v1)",
    ghost="Filter items",
)
bindings = None
if len(sys.argv) > 4:
    records = Path(sys.argv[4])
    records.write_text(tui_picker.format_records(page), encoding="utf-8")
    bindings = tui_picker.DynamicBindings(
        helper_command=("sh", "-c", 'cat "$1"', "render", str(records)),
        state_file=records, allow_step=False, allow_view_toggle=False, allow_refresh=False,
        render_on_resize=True,
    )
try:
    selected = tui_picker.select(page, bindings=bindings)
    print("SELECTED=" + selected, flush=True)
except KeyboardInterrupt:
    print("CANCELLED", flush=True)
    raise SystemExit(130)
"""


DYNAMIC_HARNESS = """
import json, os, sys, tempfile
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import tui_picker

MODELS = [
    {"key": "alpha", "name": "Alpha Base", "levels": ("low", "medium", "high"), "default": "medium", "tags": "provider-a slug-alpha"},
    {"key": "beta", "name": "Beta Pro", "levels": ("low", "medium", "high", "xhigh"), "default": "medium", "tags": "provider-b slug-beta"},
    {"key": "qwen", "name": "Qwen 3.8 Max", "levels": ("off", "low", "high"), "default": "high", "tags": "provider-q slug-qwen"},
    {"key": "fixed", "name": "Fixed Mini", "levels": (), "default": "", "tags": "provider-f slug-fixed"},
]

EFFORT_TOKENS = ("off", "low", "med", "medium", "high", "xh", "xhigh", "max")
EFFORT_ALIAS = {"med": "medium", "xh": "xhigh"}


class DemoSession:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.state_file = tmp / "state.json"
        self.auto_flag = tmp / "auto_flat.flag"
        self.manual_flag = tmp / "manual_flat.flag"
        self.fam_label = tmp / "label_fam.txt"
        self.flat_label = tmp / "label_flat.txt"
        self.records_file = tmp / "records.dat"
        self.efforts = {m["key"]: m["default"] for m in MODELS}
        self.models = list(MODELS)
        self.refresh_count = 0
        self.fam_label.write_text(" Demo · 模型 ", encoding="utf-8")
        self.flat_label.write_text(" Demo · 全部档位 ", encoding="utf-8")

    def build_page(self, view: str = "model") -> tui_picker.PickerPage:
        use_color = tui_picker.color_enabled()
        rows = []
        if view == "flat":
            for m in self.models:
                levels = m["levels"] or ("",)
                for lvl in levels:
                    label = f"{m['name']} ({lvl})" if lvl else m["name"]
                    rows.append(
                        tui_picker.PickerRow(
                            key=f"variant:{m['key']}:{lvl}",
                            wide_summary=tui_picker.cell(label, 24),
                            narrow_summary=tui_picker.cell(label, 20),
                            details=f"flat:{m['key']}:{lvl or 'fixed'}\\n{m['name']}",
                            search_text=f"{m['tags']} {lvl}",
                            plain_label=label,
                        )
                    )
            return tui_picker.PickerPage(
                header_wide="Model (Variant)",
                header_narrow="Model",
                rows=tuple(rows),
                default_index=1,
                border_label=self.flat_label.read_text(encoding="utf-8"),
                subtitle="Ctrl+T 视图 · Ctrl+R 刷新 (demo+1)",
                subtitle_narrow="Ctrl+T · Ctrl+R",
                ghost="输入筛选",
            )

        for m in self.models:
            active = self.efforts.get(m["key"], m["default"])
            bar_w = tui_picker.format_effort_bar(m["levels"], active, wide=True, max_width=24, color=use_color)
            bar_n = tui_picker.format_effort_bar(m["levels"], active, wide=False, color=use_color)
            rows.append(
                tui_picker.PickerRow(
                    key=f"model:{m['key']}",
                    wide_summary=f"{tui_picker.cell(m['name'], 14)}  {tui_picker.cell(bar_w, 24)}",
                    narrow_summary=f"{tui_picker.cell(m['name'], 12)}  {tui_picker.cell(bar_n, 8)}",
                    details=f"detail:{m['key']}:{active or 'fixed'}\\nrefresh={self.refresh_count}",
                    search_text=f"{m['tags']} {' '.join(m['levels'])}",
                    plain_label=m["name"],
                )
            )
        return tui_picker.PickerPage(
            header_wide=f"{tui_picker.cell('模型', 14)}  档位 (←/→)",
            header_narrow=f"{tui_picker.cell('模型', 12)}  档位",
            rows=tuple(rows),
            default_index=1,
            border_label=self.fam_label.read_text(encoding="utf-8"),
            subtitle="Ctrl+T 视图 · Ctrl+R 刷新 (demo+1)",
            subtitle_narrow="Ctrl+T · Ctrl+R",
            ghost="输入筛选",
        )

    def _write_view(self, view: str) -> str:
        page = self.build_page(view)
        recs = tui_picker.format_records(page)
        tui_picker.write_records_atomic(self.records_file, recs)
        return recs

    def step(self, key: str, delta: int, pos: str) -> str:
        if self.manual_flag.exists() or self.auto_flag.exists():
            return ""
        if not key.startswith("model:"):
            return ""
        mk = key.removeprefix("model:")
        m = next((x for x in self.models if x["key"] == mk), None)
        if not m or len(m["levels"]) < 2:
            return ""
        levels = m["levels"]
        idx = levels.index(self.efforts[mk])
        nxt = max(0, min(len(levels) - 1, idx + delta))
        if nxt == idx:
            return ""  # Clamped boundary: no-op, zero flicker
        self.efforts[mk] = levels[nxt]
        self._write_view("model")
        return tui_picker.reload_action(self.records_file, pos=pos)

    def sync_query(self, key: str, pos: str, query: str) -> str:
        del key, pos
        if self.manual_flag.exists():
            return ""
        tokens = query.strip().lower().split()
        want_flat = False
        if len(tokens) >= 2:
            effort_toks = [EFFORT_ALIAS.get(t, t) for t in tokens if t in EFFORT_TOKENS]
            name_toks = [t for t in tokens if t not in EFFORT_TOKENS]
            if effort_toks and name_toks:
                for m in self.models:
                    hay = f"{m['name']} {m['tags']}".lower()
                    if all(nt in hay for nt in name_toks) and any(et in m["levels"] for et in effort_toks):
                        want_flat = True
                        break
        if want_flat and not self.auto_flag.exists():
            self.auto_flag.write_text("1", encoding="utf-8")
            self._write_view("flat")
            return tui_picker.reload_action(
                self.records_file,
                border_label=self.flat_label.read_text(encoding="utf-8"),
            )
        if not want_flat and self.auto_flag.exists():
            self.auto_flag.unlink(missing_ok=True)
            self._write_view("model")
            return tui_picker.reload_action(
                self.records_file,
                border_label=self.fam_label.read_text(encoding="utf-8"),
            )
        return ""

    def toggle_view(self, key: str, pos: str, query: str) -> str:
        del pos, query
        if self.manual_flag.exists() or self.auto_flag.exists():
            self.manual_flag.unlink(missing_ok=True)
            self.auto_flag.unlink(missing_ok=True)
            target = 1
            if key.startswith("variant:"):
                mk = key.split(":")[1]
                for i, m in enumerate(self.models, 1):
                    if m["key"] == mk:
                        target = i
                        break
            self._write_view("model")
            return tui_picker.reload_action(
                self.records_file,
                pos=target,
                border_label=self.fam_label.read_text(encoding="utf-8"),
            )
        self.manual_flag.write_text("1", encoding="utf-8")
        self.auto_flag.unlink(missing_ok=True)
        self._write_view("flat")
        return tui_picker.reload_action(
            self.records_file,
            pos=1,
            border_label=self.flat_label.read_text(encoding="utf-8"),
        )

    def refresh(self) -> str:
        self.refresh_count += 1
        if not any(m["key"] == "delta" for m in self.models):
            self.models.append({
                "key": "delta",
                "name": "Delta New",
                "levels": ("low", "high"),
                "default": "high",
                "tags": "provider-d slug-delta",
            })
            self.efforts["delta"] = "high"
        view = "flat" if (self.manual_flag.exists() or self.auto_flag.exists()) else "model"
        return tui_picker.format_records(self.build_page(view))

    def dispatch(self, raw: str) -> str:
        parts = raw.rstrip("\\r\\n").split("\\x1f")
        act = parts[0] if parts else ""
        if act == "step":
            return self.step(parts[1] if len(parts) > 1 else "", int(parts[2] or 1), parts[3] if len(parts) > 3 else "1")
        if act == "sync-query":
            return self.sync_query(parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else "1", parts[3] if len(parts) > 3 else "")
        if act == "toggle-view":
            return self.toggle_view(parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else "1", parts[3] if len(parts) > 3 else "")
        if act == "refresh":
            return self.refresh()
        return ""


with tempfile.TemporaryDirectory(prefix="tp-") as td:
    tmp = Path(td)
    sess = DemoSession(tmp)
    page = sess.build_page("model")
    with tui_picker.PickerServer(sess, tmp / "s") as srv:
        bindings = tui_picker.DynamicBindings(
            helper_command=("true",),
            state_file=sess.state_file,
            auto_flat_flag=sess.auto_flag,
            manual_flat_flag=sess.manual_flag,
            family_label_file=sess.fam_label,
            flat_label_file=sess.flat_label,
            next_pos_file=None,
            socket_path=srv.socket_path,
            nc_executable=srv.nc_executable,
            allow_step=True,
            allow_view_toggle=True,
            allow_refresh=True,
            auto_flat_tokens=EFFORT_TOKENS,
            use_query_view_sync=True,
        )
        try:
            selected = tui_picker.select(page, bindings=bindings)
            effort = ""
            if selected.startswith("model:"):
                effort = sess.efforts.get(selected.removeprefix("model:"), "")
            print(f"SELECTED={selected}|EFFORT={effort}", flush=True)
        except KeyboardInterrupt:
            print("CANCELLED", flush=True)
            raise SystemExit(130)
"""


SAMPLE_ROWS = [
    {
        "key": "alpha",
        "wide_summary": "Alpha Model      Fast",
        "narrow_summary": "Alpha Model",
        "details": "alpha-detail",
        "search_text": "alpha-slug provider-x fast",
        "plain_label": "Alpha Model",
    },
    {
        "key": "beta",
        "wide_summary": "Beta Model       Deep",
        "narrow_summary": "Beta Model",
        "details": "beta-detail",
        "search_text": "beta-slug provider-y deep",
        "plain_label": "Beta Model",
    },
    {
        "key": "gamma",
        "wide_summary": "Gamma Special    Max",
        "narrow_summary": "Gamma Special",
        "details": "gamma-detail",
        "search_text": "gamma-slug provider-z max",
        "plain_label": "Gamma Special",
    },
]


class TuiPickerUnitTests(unittest.TestCase):
    def test_strip_ansi_display_text_and_color_enabled(self):
        styled = "\x1b[1;34m[HIGH]\x1b[0m  模型\t名称"
        self.assertEqual(tui_picker.strip_ansi(styled), "[HIGH]  模型\t名称")
        self.assertEqual(tui_picker.display_text(styled), "[HIGH] 模型 名称")
        self.assertTrue(tui_picker.color_enabled({}))
        self.assertFalse(tui_picker.color_enabled({"NO_COLOR": ""}))
        self.assertEqual(tui_picker.style_accent("[XH]", color=False), "[XH]")
        self.assertIn("\x1b[1;34m", tui_picker.style_accent("[XH]", color=True))
        self.assertIn("\x1b[2m", tui_picker.style_dim("low", color=True))
        self.assertIn("\x1b[36m", tui_picker.style_badge("默认", color=True))
        self.assertIn("\x1b[33m", tui_picker.style_warn("0%", color=True))

    def test_cell_width_handles_cjk_zero_width_and_ansi(self):
        self.assertEqual(tui_picker.cell_width("abc"), 3)
        self.assertEqual(tui_picker.cell_width("模型"), 4)
        self.assertEqual(tui_picker.cell_width("\x1b[1;34m模型\x1b[0m"), 4)
        self.assertEqual(tui_picker.cell_width("e\u0301\u200b"), 1)

    def test_cell_width_and_cell_handle_vs16_emoji_promotion_and_clusters(self):
        # VS16 (U+FE0F) promotes narrow symbol bases (✈️, ⚙️, ❤️) to 2 terminal cells.
        self.assertEqual(tui_picker.cell_width("✈️"), 2)
        self.assertEqual(tui_picker.cell_width("⚙️"), 2)
        self.assertEqual(tui_picker.cell_width("❤️"), 2)
        self.assertEqual(tui_picker.cell_width("🔋"), 2)
        # Already wide emoji + VS16 stays 2 cells (never 3).
        self.assertEqual(tui_picker.cell_width("⚡\ufe0f"), 2)
        # Keycap & regional-indicator flag & ZWJ clusters stay 2 cells.
        self.assertEqual(tui_picker.cell_width("1\ufe0f\u20e3"), 2)
        self.assertEqual(tui_picker.cell_width("🇯🇵"), 2)
        self.assertEqual(tui_picker.cell_width("👨\u200d💻"), 2)
        self.assertEqual(tui_picker.cell_width("🏳\ufe0f\u200d🌈"), 2)
        # display_text() preserves ZWJ emoji clusters intact (never splits into 5 cells).
        self.assertEqual(tui_picker.display_text("👨\u200d💻 dev"), "👨\u200d💻 dev")
        self.assertEqual(tui_picker.cell_width(tui_picker.display_text("👨\u200d💻")), 2)
        self.assertEqual(tui_picker.display_text("🏳\ufe0f\u200d🌈 flag"), "🏳\ufe0f\u200d🌈 flag")
        self.assertEqual(tui_picker.cell_width(tui_picker.display_text("🏳\ufe0f\u200d🌈")), 2)
        # Non-emoji ASCII followed by VS16 is NOT promoted.
        self.assertEqual(tui_picker.cell_width("a\ufe0f"), 1)

        # Exact padding & cluster-atomic truncation (never splits \u2708 from \ufe0f).
        fitted = tui_picker.cell("1:4.1 ✈️", 8)
        self.assertEqual(fitted, "1:4.1 ✈️")
        self.assertEqual(tui_picker.cell_width(fitted), 8)
        padded = tui_picker.cell("1:4.1 ✈️", 12)
        self.assertEqual(tui_picker.cell_width(padded), 12)
        clipped = tui_picker.cell("1:4.1 ✈️", 7)
        self.assertEqual(tui_picker.cell_width(clipped), 7)
        self.assertNotIn("\u2708", clipped)
        self.assertEqual(clipped, "1:4.1 …")
        clipped_mid = tui_picker.cell("a✈️b", 3)
        self.assertEqual(tui_picker.cell_width(clipped_mid), 3)
        self.assertEqual(clipped_mid, "a… ")

    def test_concurrent_picker_server_avoids_head_of_line_blocking(self):
        import socket as sock_mod
        import tempfile
        import threading

        started = threading.Event()
        release = threading.Event()

        def handler(raw: str) -> str:
            cmd = raw.strip()
            if cmd == "slow":
                started.set()
                release.wait(timeout=3.0)
                return "SLOW_DONE"
            return "FAST_OK"

        def query(sock_path: Path, msg: str) -> str:
            with sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM) as c:
                c.settimeout(2.0)
                c.connect(str(sock_path))
                c.sendall((msg + "\n").encode("utf-8"))
                chunks: list[bytes] = []
                while True:
                    data = c.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                return b"".join(chunks).decode("utf-8")

        with tempfile.TemporaryDirectory(prefix="tp-", dir="/tmp") as td:
            sp = Path(td) / "s"
            with tui_picker.PickerServer(handler, sp, concurrent=True) as srv:
                if srv.socket_path is None:
                    self.skipTest("AF_UNIX PickerServer unavailable on this platform")
                slow_out: list[str] = []
                t = threading.Thread(target=lambda: slow_out.append(query(sp, "slow")))
                t.start()
                self.assertTrue(started.wait(timeout=2.0))
                t0 = time.monotonic()
                fast_resp = query(sp, "fast")
                elapsed = time.monotonic() - t0
                self.assertEqual(fast_resp, "FAST_OK")
                self.assertLess(elapsed, 0.5)
                release.set()
                t.join(timeout=2.0)
                self.assertEqual(slow_out, ["SLOW_DONE"])

    def test_cell_truncates_and_pads_plain_and_ansi_safely(self):
        padded = tui_picker.cell("模型", 6)
        self.assertEqual(tui_picker.cell_width(padded), 6)
        clipped = tui_picker.cell("很长的中文模型名称", 7)
        self.assertEqual(tui_picker.cell_width(clipped), 7)
        self.assertIn("…", clipped)

        ansi_src = "\x1b[2m很长的中文模型名称\x1b[0m"
        ansi_clipped = tui_picker.cell(ansi_src, 7)
        self.assertEqual(tui_picker.cell_width(ansi_clipped), 7)
        self.assertEqual(tui_picker.strip_ansi(ansi_clipped), "很长的…")
        self.assertIn("\x1b[0m", ansi_clipped)
        # Even width=6 with CJK avoids slicing escape codes and pads to exact width.
        ansi_even = tui_picker.cell(ansi_src, 6)
        self.assertEqual(tui_picker.cell_width(ansi_even), 6)
        self.assertEqual(tui_picker.strip_ansi(ansi_even), "很长… ")
        self.assertTrue(ansi_even.rstrip(" ").endswith("\x1b[0m"))
        self.assertEqual(tui_picker.cell("anything", 0), "")
        self.assertEqual(tui_picker.strip_ansi(tui_picker.cell(ansi_src, 1)), "…")

    def test_format_effort_bar_wide_narrow_fixed_and_windowing(self):
        # Empty / fixed
        self.assertEqual(tui_picker.strip_ansi(tui_picker.format_effort_bar((), "")), "固定")
        self.assertEqual(tui_picker.format_effort_bar((), "", fixed_label="—", color=False), "—")
        self.assertEqual(tui_picker.format_effort_bar(("high",), "high", wide=True, color=False), "固定 (high)")
        self.assertEqual(tui_picker.format_effort_bar(("high",), "high", wide=False, color=False), "固定")
        self.assertEqual(
            tui_picker.format_effort_bar(("high",), "high", fixed_label="固定 (high)", wide=True, color=False),
            "固定 (high)",
        )

        # Standard 4-level wide & narrow
        levels = ("low", "medium", "high", "xhigh")
        wide_plain = tui_picker.format_effort_bar(levels, "xhigh", wide=True, color=False)
        self.assertEqual(wide_plain, "low · med · high · [XH]")
        wide_ansi = tui_picker.format_effort_bar(levels, "xhigh", wide=True, color=True)
        self.assertEqual(tui_picker.strip_ansi(wide_ansi), wide_plain)
        self.assertIn("\x1b[1;34m[XH]\x1b[0m", wide_ansi)
        self.assertIn("\x1b[2mlow\x1b[0m", wide_ansi)
        self.assertEqual(tui_picker.format_effort_bar(levels, "xhigh", wide=False, color=False), "[XH]")

        # Non-ASCII level ("默认")
        claude_levels = ("默认", "low", "medium", "high", "xhigh", "max")
        self.assertTrue(
            tui_picker.format_effort_bar(claude_levels, "默认", wide=True, color=False).startswith("[默认] · low")
        )

        # 7-level windowing around active never slices brackets
        seven = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
        for active, expected_pill in (("off", "[OFF]"), ("high", "[HIGH]"), ("max", "[MAX]")):
            win = tui_picker.format_effort_bar(seven, active, wide=True, max_width=24, color=True)
            plain = tui_picker.strip_ansi(win)
            self.assertLessEqual(tui_picker.cell_width(win), 24, plain)
            self.assertIn(expected_pill, plain)
            if active == "off":
                self.assertFalse(plain.startswith("‹ "))
                self.assertTrue(plain.endswith(" ›"))
            elif active == "max":
                self.assertTrue(plain.startswith("‹ "))
                self.assertFalse(plain.endswith(" ›"))
            else:
                self.assertTrue(plain.startswith("‹ ") or plain.endswith(" ›"))

    def test_fzf_action_selects_safe_delimiter(self):
        self.assertEqual(tui_picker.fzf_action("change-header", "Ctrl+C (ok)"), "change-header[Ctrl+C (ok)]")
        self.assertEqual(tui_picker.fzf_action("change-header", "[a] (b)"), "change-header{[a] (b)}")
        self.assertEqual(tui_picker.fzf_action("change-footer", "[a](b){c}<d>"), "change-footer~[a](b){c}<d>~")

    def test_reload_action_composes_pos_and_chrome_updates(self):
        act = tui_picker.reload_action(
            Path("/tmp/r.dat"),
            pos=3,
            border_label=" Demo (v2) ",
            header="A+B",
            footer="↑/↓ 选",
        )
        self.assertIn("reload-sync[cat /tmp/r.dat]", act)
        self.assertIn("+pos(3)", act)
        self.assertIn("+change-border-label[ Demo (v2) ]", act)
        self.assertIn("+change-header[A+B]", act)
        self.assertIn("+change-footer[↑/↓ 选]", act)

    def test_responsive_fzf_height_fits_short_and_tall_panes(self):
        total, preview = tui_picker._fzf_height(10, 14)
        self.assertLessEqual(total, 14)
        self.assertEqual(preview, 2)
        total_tall, preview_tall = tui_picker._fzf_height(6, 36, dynamic=True)
        self.assertLessEqual(total_tall, 22)  # no bloated 13-row forced floor for 6 items
        self.assertEqual(preview_tall, 3)
        total_big, _ = tui_picker._fzf_height(22, 42, dynamic=True)
        self.assertGreaterEqual(total_big, 30)  # tall terminals reveal up to 24 rows
        _, custom_prev = tui_picker._fzf_height(10, 24, preview_lines=4)
        self.assertEqual(custom_prev, 4)

    def test_default_footer_hints_fit_narrow_and_wide_chrome_budgets(self):
        narrow_budget = tui_picker.MIN_FZF_COLUMNS - tui_picker.ROW_CHROME_WIDTH
        wide_budget = tui_picker.WIDE_THRESHOLD - tui_picker.ROW_CHROME_WIDTH
        self.assertEqual(narrow_budget, 36)
        self.assertEqual(wide_budget, 70)
        for bindings in (
            None,
            tui_picker.DynamicBindings(helper_command=("true",), state_file=Path("/tmp/s"), allow_step=True),
            tui_picker.DynamicBindings(helper_command=("true",), state_file=Path("/tmp/s"), allow_step=False),
        ):
            hints = tui_picker._resolve_footer_hints(bindings, "模型")
            for key, text in hints.items():
                limit = narrow_budget if key.endswith("_narrow") else wide_budget
                self.assertLessEqual(
                    tui_picker.cell_width(text),
                    limit,
                    f"{key}={text!r} ({tui_picker.cell_width(text)} > {limit})",
                )

    def test_format_records_appends_hidden_search_and_respects_no_color(self):
        row = tui_picker.PickerRow(
            key="k1",
            wide_summary="\x1b[1;34mModel A\x1b[0m",
            narrow_summary="\x1b[1;34mA\x1b[0m",
            details="\x1b[2mmeta\x1b[0m",
            search_text="secret-slug gcp",
        )
        page = tui_picker.PickerPage("H", "H", (row,))
        colored = tui_picker.format_records(page, search_pad_width=120, color=True)
        self.assertIn("\x1b[1;34mModel A\x1b[0m", colored)
        self.assertIn("secret-slug gcp", colored.split("\0")[1].split("\t")[1])
        self.assertIn("secret-slug gcp", colored.split("\0")[1].split("\t")[2])

        plain = tui_picker.format_records(page, search_pad_width=120, color=False)
        self.assertNotIn("\x1b[", plain)
        self.assertIn("secret-slug gcp", plain)

    def test_text_fallback_matches_index_tokens_strips_ansi_and_lists_ambiguous(self):
        rows = (
            tui_picker.PickerRow("alpha", "\x1b[34mAlpha Pro\x1b[0m", "\x1b[34mAlpha\x1b[0m", "", "fast", "\x1b[34mAlpha Pro\x1b[0m"),
            tui_picker.PickerRow("beta", "\x1b[34mBeta Pro\x1b[0m", "\x1b[34mBeta\x1b[0m", "", "deep", "\x1b[34mBeta Pro\x1b[0m"),
        )
        page = tui_picker.PickerPage("H", "H", rows, default_index=2, border_label=" Pick ")
        with patch.object(sys, "stdin", io.StringIO("\n")), patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(tui_picker.select_with_text(page), "beta")
        # Typing "34" must NOT match ANSI code \x1b[34m; typing "pro" lists both candidates, then "1" picks alpha.
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO("34\npro\n1\n")), patch.object(sys, "stderr", err):
            self.assertEqual(tui_picker.select_with_text(page), "alpha")
        out = err.getvalue()
        self.assertNotIn("\x1b[", out)
        self.assertIn("没有匹配的模型", out)
        self.assertIn("匹配到多个模型", out)
        self.assertIn("1. Alpha Pro", out)
        self.assertIn("2. Beta Pro", out)
        with patch.object(sys, "stdin", io.StringIO("q\n")), patch.object(sys, "stderr", io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                tui_picker.select_with_text(page)


class PickerPTY:
    def __init__(self, script: str, args: list[str], *, columns: int = 96, lines: int = 24):
        self.master, self.slave = pty.openpty()
        self.resize(columns, lines)
        self.before = termios.tcgetattr(self.slave)
        env = dict(os.environ, TERM="xterm-256color")
        for key in ("LINES", "COLUMNS", "NO_COLOR"):
            env.pop(key, None)
        self.proc = subprocess.Popen(
            [sys.executable, "-c", script, str(ROOT / "lib"), *args],
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            env=env,
            start_new_session=True,
        )
        self.output = b""
        self.tail = b""

    def resize(self, columns: int, lines: int) -> None:
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))

    def wait_for(self, text: str, timeout: float = 5.0) -> bytes:
        target = text.encode("utf-8")
        deadline = time.monotonic() + timeout
        while target not in self.output:
            if time.monotonic() >= deadline:
                raise AssertionError(f"did not observe {text!r}: {self.output[-700:]!r}")
            if select.select([self.master], [], [], 0.05)[0]:
                chunk = os.read(self.master, 65536)
                pending = self.tail + chunk
                for _ in range(pending.count(b"\x1b[6n")):
                    os.write(self.master, b"\x1b[1;1R")
                self.tail = pending[-3:]
                self.output += chunk
            elif self.proc.poll() is not None:
                raise AssertionError(f"exited early: {self.output[-700:]!r}")
        return self.output

    def send(self, data: bytes) -> None:
        self.output = b""
        os.write(self.master, data)

    def finish(self, expected: str, code: int = 0) -> None:
        self.wait_for(expected)
        if self.proc.wait(timeout=3) != code:
            raise AssertionError(f"unexpected exit code {self.proc.returncode}")
        if termios.tcgetattr(self.slave) != self.before:
            raise AssertionError("terminal settings not restored")

    def close(self) -> None:
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(timeout=3)
        os.close(self.master)
        os.close(self.slave)


@unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
class TuiPickerPTYTests(unittest.TestCase):
    def spawn_static(self, *, columns: int = 96, lines: int = 24, default_index: int = 2) -> PickerPTY:
        p = PickerPTY(STATIC_HARNESS, [json.dumps(SAMPLE_ROWS), str(default_index)], columns=columns, lines=lines)
        self.addCleanup(p.close)
        p.wait_for("beta-detail")
        return p

    def spawn_dynamic(self, *, columns: int = 96, lines: int = 24) -> PickerPTY:
        p = PickerPTY(DYNAMIC_HARNESS, [], columns=columns, lines=lines)
        self.addCleanup(p.close)
        p.wait_for("detail:alpha:medium")
        return p

    def test_enter_launches_default_and_restores_tty(self):
        p = self.spawn_static()
        self.assertIn("Enter 启动".encode("utf-8"), p.output)
        p.send(b"\r")
        p.finish("SELECTED=beta")

    def test_hidden_search_matches_wide_and_narrow_without_leakage(self):
        for cols, lines in ((96, 24), (60, 14)):
            with self.subTest(size=(cols, lines)):
                p = self.spawn_static(columns=cols, lines=lines)
                self.assertNotIn("··".encode("utf-8"), p.output)
                self.assertNotIn(b"gamma-slug", p.output)
                p.send(b"gamma-slug")
                p.wait_for("gamma-detail")
                p.send(b"\r")
                p.finish("SELECTED=gamma")

    def test_search_esc_clears_and_pinned_footer_updates(self):
        p = self.spawn_static()
        p.send(b"Gamma Max")
        p.wait_for("gamma-detail")
        self.assertIn("Esc 清空".encode("utf-8"), p.output)
        p.send(b"\x1b")
        p.wait_for("3/3")
        self.assertIsNone(p.proc.poll())
        p.send(b"\x1b")
        p.finish("CANCELLED", 130)

    def test_short_and_min_split_pane_runs_fzf_cleanly(self):
        p = self.spawn_static(columns=44, lines=12)
        self.assertIn("Esc 取消".encode("utf-8"), p.output)
        p.send(b"\x1b[B\r")
        p.finish("SELECTED=gamma")

        pd = self.spawn_dynamic(columns=44, lines=12)
        self.assertIn("↑/↓ 选 · ←/→ 调档 · Enter · Esc 取消".encode("utf-8"), pd.output)
        pd.send(b"\x1b")
        pd.finish("CANCELLED", 130)

    def test_bracketed_paste_does_not_accidental_submit_without_enter(self):
        p = self.spawn_static()
        p.send(b"\x1b[200~Alpha Fast\x1b[201~")
        p.wait_for("alpha-detail")
        time.sleep(0.1)
        self.assertIsNone(p.proc.poll())
        p.send(b"\r")
        p.finish("SELECTED=alpha")

    def test_sigwinch_resize_updates_header_and_footer(self):
        p = self.spawn_static(columns=96, lines=24)
        self.assertIn(b"Choose an entry (v1)", p.output)
        p.output = b""
        p.resize(60, 16)
        os.killpg(p.proc.pid, signal.SIGWINCH)
        p.wait_for("Choose (v1)")
        p.send(b"\r")
        p.finish("SELECTED=beta")

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_tmux_resize_redraws_one_picker_and_restores_the_callers_screen(self):
        with tempfile.TemporaryDirectory(prefix="picker-tmux-", dir="/tmp") as tmp:
            socket = str(Path(tmp) / "tmux.sock")
            server = ["tmux", "-S", socket, "-f", "/dev/null"]

            def tmux(*args):
                return subprocess.check_output([*server, *args], text=True).rstrip("\n")

            def screen_with(pane, value):
                deadline = time.monotonic() + 5
                while True:
                    screen = tmux("capture-pane", "-pt", pane)
                    if value in screen:
                        return screen
                    if time.monotonic() >= deadline:
                        self.fail(f"Missing {value!r} in tmux pane:\n{screen}")
                    time.sleep(.03)

            try:
                for outer_alt in (False, True):
                    with self.subTest(outer_alt=outer_alt):
                        session = f"picker-{int(outer_alt)}"
                        outer = r"printf '\033[?1049h\033[H'; " if outer_alt else ""
                        pane = tmux(
                            "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", session,
                            "-x", "159", "-y", "38", "/bin/sh", "-c",
                            outer + 'echo SHELL-BEFORE; "$@"; echo PICKER-EXIT-$?; read -r _',
                            "picker-test", sys.executable, "-c", STATIC_HARNESS,
                            str(ROOT / "lib"), json.dumps(SAMPLE_ROWS), "2", str(Path(tmp) / "records"),
                        )
                        screen_with(pane, "beta-detail")
                        self.assertEqual(tmux("display-message", "-pt", pane, "#{alternate_on}"), "1")
                        tmux("send-keys", "-t", pane, "-l", "Gamma")
                        screen_with(pane, "gamma-detail")
                        tmux("resize-window", "-t", session, "-x", "60")
                        screen_with(pane, "Choose (v1)")
                        tmux("resize-window", "-t", session, "-x", "159")
                        wide = screen_with(pane, "Choose an entry (v1)")
                        self.assertEqual(wide.count("搜索 ›"), 1)
                        self.assertIn("搜索 › Gamma", wide)
                        self.assertIn("gamma-detail", wide)
                        tmux("send-keys", "-t", pane, "C-c")
                        restored = screen_with(pane, "PICKER-EXIT-130")
                        self.assertIn("SHELL-BEFORE", restored)
                        self.assertNotIn("搜索 ›", restored)
                        self.assertEqual(tmux("display-message", "-pt", pane, "#{alternate_on}"), str(int(outer_alt)))
            finally:
                subprocess.run([*server, "kill-server"], stderr=subprocess.DEVNULL)

    def test_dynamic_unconditional_arrows_shift_arrows_and_alt_arrows(self):
        p = self.spawn_dynamic()
        # Pinned footer advertises arrow keys clearly.
        self.assertIn("←/→ 调档".encode("utf-8"), p.output)

        # Empty query: Right steps Alpha medium -> high; Shift+Right clamps at high; Left steps back -> medium.
        p.send(b"\x1b[C")
        p.wait_for("detail:alpha:high")
        p.send(b"\x1b[1;2C")  # Shift+Right at max boundary -> clamped no-op
        time.sleep(0.1)
        p.send(b"\x1b[D")
        p.wait_for("detail:alpha:medium")

        # Active query: filter "Pro" (matches Beta Pro), press Right -> STILL steps effort (medium -> high -> xhigh)!
        p.send(b"Pro")
        p.wait_for("detail:beta:medium")
        p.send(b"\x1b[C")
        p.wait_for("detail:beta:high")
        p.send(b"\x1b[1;2C")  # Shift+Right -> xhigh
        p.wait_for("detail:beta:xhigh")

        # Alt+Left moves cursor inside query ("Pro" -> insert "x" before "o" -> "Prxo" -> 0/4 -> Backspace restores "Pro").
        p.send(b"\x1b[1;3D")
        time.sleep(0.08)
        p.send(b"x")
        p.wait_for("0/4")
        p.send(b"\x7f")
        p.wait_for("detail:beta:xhigh")

        p.send(b"\r")
        p.finish("SELECTED=model:beta|EFFORT=xhigh")

    def test_dynamic_smart_auto_flat_and_layered_esc(self):
        p = self.spawn_dynamic()

        # 1. Multi-word model name ("Beta Pro") stays in primary view and arrows still step effort!
        p.send(b"Beta Pro")
        p.wait_for("detail:beta:medium")
        self.assertNotIn("全部档位".encode("utf-8"), p.output)
        p.send(b"\x1b[C")
        p.wait_for("detail:beta:high")

        # 2. Esc clears query without cancelling; "Qwen Max" (no max thinking) stays in primary view!
        p.send(b"\x1b")
        p.wait_for("4/4")
        p.send(b"Qwen Max")
        p.wait_for("detail:qwen:high")
        self.assertNotIn("全部档位".encode("utf-8"), p.output)

        # 3. Real effort query ("Beta low") auto-expands to flat and switches footer to omit "←/→ 调档".
        p.send(b"\x1b")
        p.wait_for("4/4")
        p.send(b"Beta low")
        p.wait_for("flat:beta:low")
        self.assertIn("全部档位".encode("utf-8"), p.output)
        after_flat = p.output.rsplit("全部档位".encode("utf-8"), 1)[-1]
        self.assertIn("↑/↓ 选 · Enter 启动 · Esc 清空".encode("utf-8"), after_flat)
        self.assertNotIn("←/→ 调档".encode("utf-8"), after_flat)

        # 4. Esc clears query & collapses auto-flat back to primary view (restoring "←/→ 调档").
        p.send(b"\x1b")
        p.wait_for("Demo · 模型")
        p.wait_for("←/→ 调档")

        # 5. Ctrl+T manual flat -> footer shows "Esc 返回" -> Esc #1 collapses back -> Esc #2 aborts.
        p.send(b"\x14")
        p.wait_for("Esc 返回")
        self.assertNotIn("←/→ 调档".encode("utf-8"), p.output)
        p.send(b"\x1b")
        p.wait_for("Demo · 模型")
        p.wait_for("←/→ 调档")
        p.send(b"\x1b")
        p.finish("CANCELLED", 130)

    def test_dynamic_ctrl_r_preserves_pos_and_restores_subtitle_with_parens(self):
        p = self.spawn_dynamic()
        # Move down to row 2 (Beta Pro), then press Ctrl+R.
        p.send(b"\x1b[B")
        p.wait_for("detail:beta:medium")
        p.send(b"\x12")  # Ctrl+R adds Delta New and increments refresh=1
        p.wait_for("refresh=1")
        # Focus stays on row 2 (Beta Pro) and subtitle with "(demo+1)" is restored cleanly.
        self.assertIn(b"detail:beta:medium", p.output)
        self.assertIn(b"(demo+1)", p.output)
        p.send(b"\r")
        p.finish("SELECTED=model:beta|EFFORT=medium")


if __name__ == "__main__":
    unittest.main()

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
        render_on_resize=True, refresh_with_key="keyed" in sys.argv[5:],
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


def _make_detailed_rows(count: int) -> list[dict[str, str]]:
    return [
        {
            "key": f"r{i:02d}",
            "wide_summary": f"Row {i:02d}       WIDE-COL",
            "narrow_summary": f"Row {i:02d}",
            "details": f"detail1-{i:02d}\ndetail2-{i:02d}\ndetail3-{i:02d}",
            "search_text": f"slug-{i:02d} item-{i:02d}",
            "plain_label": f"Row {i:02d}",
        }
        for i in range(1, count + 1)
    ]


RESIZE_HARNESS = """
import json, sys, tempfile
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import tui_picker

cfg = json.loads(sys.argv[2])
mode = cfg.get("mode", "static")
use_builder = bool(cfg.get("page_builder", False))
raw_stdout = bool(cfg.get("raw_stdout", False))
rows_data = cfg["rows"]
default_index = int(cfg.get("default_index", 1))


def build_page() -> tui_picker.PickerPage:
    cols = tui_picker.picker_columns()
    header_wide = f"Model  WIDE-HDR@{cols}" if use_builder else "Model            WideMeta"
    rows = tuple(tui_picker.PickerRow(**item) for item in rows_data)
    return tui_picker.PickerPage(
        header_wide=header_wide,
        header_narrow="Model",
        rows=rows,
        default_index=default_index,
        border_label=" Generic · Pick ",
        subtitle="Choose an entry (v1)",
        subtitle_narrow="Choose (v1)",
        ghost="Filter items",
    )


def finish_selection(selected: str) -> None:
    if raw_stdout:
        print(selected, flush=True)
    else:
        print("SELECTED=" + selected, flush=True)


page = build_page()
try:
    if mode == "dynamic":
        with tempfile.TemporaryDirectory(prefix="tp-rsz-", dir="/tmp") as td:
            tmp = Path(td)
            records = tmp / "records.dat"
            state_file = tmp / "state.json"

            def render() -> str:
                current = build_page()
                pad_w = max(tui_picker.SEARCH_PAD_WIDTH, tui_picker.picker_columns() + 40)
                text = tui_picker.format_records(current, search_pad_width=pad_w)
                tui_picker.write_records_atomic(records, text)
                return text

            render()

            def dispatch(raw: str) -> str:
                act = raw.rstrip("\\r\\n").split("\\x1f")[0]
                if act == "render":
                    return render()
                return ""

            with tui_picker.PickerServer(dispatch, tmp / "s") as srv:
                bindings = tui_picker.DynamicBindings(
                    helper_command=("sh", "-c", 'cat "$1"', "render", str(records)),
                    state_file=state_file,
                    socket_path=srv.socket_path,
                    nc_executable=srv.nc_executable,
                    allow_step=False,
                    allow_view_toggle=False,
                    allow_refresh=False,
                    render_on_resize=True,
                )
                selected = tui_picker.select(
                    page,
                    bindings=bindings,
                    page_builder=build_page if use_builder else None,
                )
                finish_selection(selected)
    else:
        selected = tui_picker.select(
            page,
            page_builder=build_page if use_builder else None,
        )
        finish_selection(selected)
except KeyboardInterrupt:
    if not raw_stdout:
        print("CANCELLED", flush=True)
    raise SystemExit(130)
"""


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

    def test_fzf_preview_lines_and_height_ceiling(self):
        self.assertEqual(tui_picker._fzf_preview_lines(12), 2)
        self.assertEqual(tui_picker._fzf_preview_lines(17), 2)
        self.assertEqual(tui_picker._fzf_preview_lines(18), 3)
        self.assertEqual(tui_picker._fzf_preview_lines(31), 3)

        # Explicit preview_lines=4 clamps cleanly on short panes while staying 4 on tall panes.
        self.assertEqual(tui_picker._fzf_preview_lines(24, preview_lines=4), 4)
        self.assertEqual(tui_picker._fzf_preview_lines(13, preview_lines=4), 3)
        self.assertEqual(tui_picker._fzf_preview_lines(12, preview_lines=4), 2)
        self.assertEqual(tui_picker._fzf_preview_lines(10, preview_lines=4), 1)
        self.assertEqual(tui_picker._fzf_preview_lines(7, preview_lines=4), 1)

        # Uncapped tall height ceilings let fzf expand cleanly when a short pane zooms.
        self.assertEqual(tui_picker._fzf_height_ceiling(6, dynamic=True), 19)
        self.assertEqual(tui_picker._fzf_height_ceiling(6, dynamic=False), 18)
        self.assertEqual(tui_picker._fzf_height_ceiling(24, dynamic=False), 36)
        self.assertEqual(tui_picker._fzf_height_ceiling(1, dynamic=False), 13)
        self.assertEqual(tui_picker._fzf_height_ceiling(1, dynamic=True), 17)
        self.assertEqual(tui_picker._fzf_height_ceiling(40, dynamic=False), 36)
        self.assertEqual(tui_picker._fzf_height_ceiling(40, dynamic=True), 35)
        self.assertEqual(tui_picker._fzf_height(6, 15, dynamic=True), (15, 2))

    def test_picker_size_prefers_stderr_tty_over_piped_stdout_and_stale_env(self):
        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 15, 39, 0, 0))
            with open(slave, "w", closefd=False) as stderr_tty:
                with (
                    patch.object(sys, "stderr", stderr_tty),
                    patch.object(sys, "stdout", io.StringIO()),
                    patch.dict(os.environ, {"COLUMNS": "199", "LINES": "55"}),
                ):
                    self.assertEqual(tui_picker.picker_size(), (39, 15))
                    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 158, 0, 0))
                    self.assertEqual(tui_picker.picker_size(), (158, 31))
        finally:
            os.close(master)
            os.close(slave)

        # Without a tty stderr, falls back cleanly to shutil.get_terminal_size().
        with (
            patch.object(sys, "stderr", io.StringIO()),
            patch.dict(os.environ, {"COLUMNS": "91", "LINES": "27"}),
        ):
            self.assertEqual(tui_picker.picker_size(), (91, 27))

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
    def __init__(
        self,
        script: str,
        args: list[str],
        *,
        columns: int = 96,
        lines: int = 24,
        pipe_stdout: bool = False,
        extra_env: dict[str, str] | None = None,
    ):
        self.master, self.slave = pty.openpty()
        self.resize(columns, lines)
        self.before = termios.tcgetattr(self.slave)
        env = dict(os.environ, TERM="xterm-256color")
        for key in ("LINES", "COLUMNS", "NO_COLOR", "TMUX", "TMUX_PANE"):
            env.pop(key, None)
        if extra_env:
            env.update(extra_env)
        self.proc = subprocess.Popen(
            [sys.executable, "-c", script, str(ROOT / "lib"), *args],
            stdin=self.slave,
            stdout=subprocess.PIPE if pipe_stdout else self.slave,
            stderr=self.slave,
            env=env,
            start_new_session=True,
        )
        self.output = b""
        self.tail = b""

    def resize(self, columns: int, lines: int) -> None:
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))

    def _consume_master(self, timeout: float) -> bool:
        if not select.select([self.master], [], [], timeout)[0]:
            return False
        try:
            chunk = os.read(self.master, 65536)
        except OSError:
            return False
        if not chunk:
            return False
        pending = self.tail + chunk
        for _ in range(pending.count(b"\x1b[6n")):
            os.write(self.master, b"\x1b[1;1R")
        self.tail = pending[-3:]
        self.output += chunk
        return True

    def wait_for(self, text: str, timeout: float = 5.0) -> bytes:
        target = text.encode("utf-8")
        deadline = time.monotonic() + timeout
        while target not in self.output:
            if time.monotonic() >= deadline:
                raise AssertionError(f"did not observe {text!r}: {self.output[-700:]!r}")
            if not self._consume_master(0.05) and self.proc.poll() is not None:
                raise AssertionError(f"exited early: {self.output[-700:]!r}")
        return self.output

    def drain(self, duration: float = 0.25) -> bytes:
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            self._consume_master(min(0.05, remaining))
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

    def finish_piped(self, code: int = 0, timeout: float = 4.0) -> str:
        assert self.proc.stdout is not None
        deadline = time.monotonic() + timeout
        while self.proc.poll() is None:
            if time.monotonic() >= deadline:
                raise AssertionError(f"timed out waiting for exit: {self.output[-700:]!r}")
            self._consume_master(0.05)
        self._consume_master(0.05)
        if self.proc.wait(timeout=3) != code:
            raise AssertionError(f"unexpected exit code {self.proc.returncode}")
        if termios.tcgetattr(self.slave) != self.before:
            raise AssertionError("terminal settings not restored")
        return self.proc.stdout.read().decode("utf-8")

    def close(self) -> None:
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(timeout=3)
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        os.close(self.master)
        os.close(self.slave)


class _TmuxHarness:
    def __init__(self, prefix: str = "picker-tmux-"):
        self._tmp = tempfile.TemporaryDirectory(prefix=prefix, dir="/tmp")
        self.tmp = Path(self._tmp.name)
        self.socket = str(self.tmp / "tmux.sock")
        self.server = ["tmux", "-S", self.socket, "-f", "/dev/null"]
        self._env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TMUX", "TMUX_PANE", "COLUMNS", "LINES", "NO_COLOR", "AIPANE_PICKER_NO_SOCKET")
            and not k.startswith("FZF_")
        }

    def __enter__(self) -> _TmuxHarness:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        subprocess.run([*self.server, "kill-server"], stderr=subprocess.DEVNULL, env=self._env)
        self._tmp.cleanup()

    def tmux(self, *args: str) -> str:
        return subprocess.check_output([*self.server, *args], text=True, env=self._env).rstrip("\n")

    def launch_pane(
        self,
        session: str,
        *,
        win_cols: int,
        win_lines: int,
        cmd: list[str],
        pane_cols: int | None = None,
        pane_lines: int | None = None,
        start_zoomed: bool = False,
    ) -> str:
        p0 = self.tmux(
            "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", session,
            "-x", str(win_cols), "-y", str(win_lines), "sleep", "300",
        )
        self.tmux("set-option", "-g", "status", "off")
        # Keep the server alive when a test's last pane exits; otherwise the next
        # new-session can reach the exiting server and fail.
        self.tmux("set-option", "-s", "exit-empty", "off")
        target = p0
        if pane_cols is not None and pane_cols < win_cols:
            target = self.tmux(
                "split-window", "-t", target, "-h", "-l", str(pane_cols),
                "-P", "-F", "#{pane_id}", "sleep", "300",
            )
        if pane_lines is not None and pane_lines < win_lines:
            target = self.tmux(
                "split-window", "-t", target, "-v", "-l", str(pane_lines),
                "-P", "-F", "#{pane_id}", "sleep", "300",
            )
        if start_zoomed:
            self.tmux("resize-pane", "-Z", "-t", target)
        self.tmux("respawn-pane", "-k", "-t", target, *cmd)
        return target

    def capture(self, pane: str, *, join_lines: bool = False) -> str:
        flags = ["-p", "-J", "-t", pane] if join_lines else ["-pt", pane]
        return self.tmux("capture-pane", *flags)

    def wait_until(
        self,
        pane: str,
        predicate,
        desc: str,
        *,
        timeout: float = 6.0,
        join_lines: bool = False,
    ) -> str:
        deadline = time.monotonic() + timeout
        while True:
            screen = self.capture(pane, join_lines=join_lines)
            if predicate(screen):
                return screen
            if time.monotonic() >= deadline:
                dims = self.tmux("display-message", "-pt", pane, "#{pane_width}x#{pane_height} alt=#{alternate_on}")
                raise AssertionError(f"timed out waiting for {desc} ({dims}):\n{screen}")
            time.sleep(0.03)

    @staticmethod
    def box_height(screen: str) -> int:
        lines = screen.splitlines()
        top = next((i for i, line in enumerate(lines) if line.startswith("┌")), None)
        bottom = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("└")), None)
        if top is None or bottom is None or bottom < top:
            return 0
        return bottom - top + 1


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

    def test_pending_model_applies_until_load_or_a_new_search(self):
        # Recreate the instant when fzf has the new rows but hasn't handled
        # load yet. The highlighted row still has the previous numeric index.
        rows = tuple(tui_picker.PickerRow(**item) for item in SAMPLE_ROWS)
        page = tui_picker.PickerPage("Model", "Model", rows)
        for query, expected in ((b"", "gamma"), (b"alpha", "alpha")):
            with self.subTest(query=query), tempfile.TemporaryDirectory() as tmp:
                records = Path(tmp) / "records"
                p = PickerPTY(STATIC_HARNESS, [json.dumps(SAMPLE_ROWS), "2", str(records), "keyed"])
                self.addCleanup(p.close)
                p.wait_for("beta-detail")
                tui_picker.refresh_action(page, records, "gamma", "", columns=96)
                if query:
                    p.send(query)
                    p.wait_for("alpha-detail")
                p.send(b"\r")
                p.finish("SELECTED=" + expected)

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

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_tmux_dynamic_resize_pane_zoom_roundtrip(self):
        cfg = json.dumps({"mode": "dynamic", "rows": _make_detailed_rows(6), "default_index": 1})
        picker_cmd = [sys.executable, "-c", RESIZE_HARNESS, str(ROOT / "lib"), cfg]
        wrapped_cmd = [
            "/bin/sh", "-c",
            'echo SHELL-BEFORE; "$@"; echo PICKER-EXIT-$?; read -r _',
            "picker-zoom", *picker_cmd,
        ]
        with _TmuxHarness() as tm:
            direct_pane = tm.launch_pane("direct", win_cols=158, win_lines=31, cmd=picker_cmd)
            direct_screen = tm.wait_until(
                direct_pane,
                lambda s: "detail3-01" in s and "Row 06" in s and "Choose an entry (v1)" in s,
                "direct 158x31 baseline",
            )
            direct_height = tm.box_height(direct_screen)
            self.assertEqual(direct_height, 19)
            tm.tmux("send-keys", "-t", direct_pane, "C-c")

            pane = tm.launch_pane(
                "split",
                win_cols=158, win_lines=31,
                pane_cols=52, pane_lines=15,
                cmd=wrapped_cmd,
            )
            small = tm.wait_until(
                pane,
                lambda s: "detail2-01" in s and "Choose (v1)" in s,
                "initial 52x15 dynamic picker",
            )
            self.assertEqual(tm.tmux("display-message", "-pt", pane, "#{alternate_on}"), "1")
            self.assertLessEqual(tm.box_height(small), 15)
            self.assertIn("detail1-01", small)
            self.assertNotIn("detail3-01", small)
            self.assertNotIn("Choose an entry (v1)", small)
            self.assertNotIn("WIDE-COL", small)

            # Zoom split 52x15 -> 158x31: box expands to 19 lines matching direct launch.
            tm.tmux("resize-pane", "-Z", "-t", pane)
            # The border label changes before fzf finishes reload-sync, so wait for
            # the wide rows and header too, not just the new label.
            zoomed = tm.wait_until(
                pane,
                lambda s: (
                    "detail3-01" in s
                    and "Choose an entry (v1)" in s
                    and "Row 06" in s
                    and "Enter 启动" in s
                    and "WIDE-COL" in s
                    and "WideMeta" in s
                ),
                "zoomed 158x31 dynamic picker",
            )
            self.assertEqual(tm.box_height(zoomed), direct_height)
            self.assertEqual(zoomed.count("搜索 ›"), 1)
            for i in range(1, 7):
                self.assertIn(f"Row {i:02d}", zoomed)
            self.assertIn("WIDE-COL", zoomed)
            self.assertIn("WideMeta", zoomed)
            self.assertIn("Enter 启动 · Esc 取消", zoomed)

            # Unzoom 158x31 -> 52x15: box shrinks back cleanly to 15 lines & 2-line preview.
            tm.tmux("resize-pane", "-Z", "-t", pane)
            unzoomed = tm.wait_until(
                pane,
                lambda s: (
                    "Choose (v1)" in s
                    and "detail3-01" not in s
                    and "WIDE-COL" not in s
                    and 0 < tm.box_height(s) <= 15
                ),
                "unzoomed 52x15 dynamic picker",
            )
            self.assertIn("detail2-01", unzoomed)
            self.assertNotIn("WIDE-COL", unzoomed)
            self.assertEqual(unzoomed.count("搜索 ›"), 1)

            # Ctrl+C restores caller's original screen cleanly.
            tm.tmux("send-keys", "-t", pane, "C-c")
            restored = tm.wait_until(pane, lambda s: "PICKER-EXIT-130" in s, "caller screen after Ctrl+C")
            self.assertIn("SHELL-BEFORE", restored)
            self.assertNotIn("搜索 ›", restored)
            self.assertEqual(tm.tmux("display-message", "-pt", pane, "#{alternate_on}"), "0")

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_tmux_static_resize_pane_zoom_and_wide_threshold_78_to_83(self):
        cfg = json.dumps({"mode": "static", "rows": _make_detailed_rows(12), "default_index": 1})
        wrapped_cmd = [
            "/bin/sh", "-c",
            'echo SHELL-BEFORE; "$@"; echo PICKER-EXIT-$?; read -r _',
            "static-zoom", sys.executable, "-c", RESIZE_HARNESS, str(ROOT / "lib"), cfg,
        ]
        with _TmuxHarness() as tm:
            pane = tm.launch_pane(
                "static",
                win_cols=158, win_lines=31,
                pane_cols=52, pane_lines=12,
                cmd=wrapped_cmd,
            )
            small = tm.wait_until(
                pane,
                lambda s: "detail1-01" in s and "Choose (v1)" in s,
                "initial 52x12 static picker",
            )
            self.assertLessEqual(tm.box_height(small), 12)
            self.assertNotIn("detail3-01", small)
            self.assertNotIn("WIDE-COL", small)

            # Zoom 52x12 -> 158x31: box expands beyond 12 lines showing all 12 rows & 3rd preview line.
            tm.tmux("resize-pane", "-Z", "-t", pane)
            zoomed = tm.wait_until(
                pane,
                lambda s: (
                    "detail3-01" in s
                    and "Choose an entry (v1)" in s
                    and "Row 12" in s
                    and "WIDE-COL" in s
                ),
                "zoomed 158x31 static picker",
            )
            self.assertGreater(tm.box_height(zoomed), 12)
            self.assertEqual(tm.box_height(zoomed), 24)
            for i in range(1, 13):
                self.assertIn(f"Row {i:02d}", zoomed)
            self.assertIn("WIDE-COL", zoomed)
            self.assertIn("输入名称筛选", zoomed)

            # Width boundary: 77 flips narrow, while 78 and 83 stay wide (never mis-flip narrow).
            for wide_cols in (78, 83):
                with self.subTest(wide_cols=wide_cols):
                    tm.tmux("resize-window", "-t", "static", "-x", "77", "-y", "31")
                    narrow = tm.wait_until(
                        pane,
                        lambda s: "Choose (v1)" in s and "Row 01" in s and "WIDE-COL" not in s,
                        "77-col narrow static picker",
                    )
                    self.assertNotIn("WIDE-COL", narrow)
                    tm.tmux("resize-window", "-t", "static", "-x", str(wide_cols), "-y", "31")
                    wide = tm.wait_until(
                        pane,
                        lambda s: "Choose an entry (v1)" in s and "WIDE-COL" in s,
                        f"{wide_cols}-col wide static picker",
                    )
                    self.assertIn("输入名称筛选", wide)

            tm.tmux("send-keys", "-t", pane, "Enter")
            done = tm.wait_until(pane, lambda s: "PICKER-EXIT-0" in s, "static picker selection")
            self.assertIn("SELECTED=r01", done)
            self.assertIn("SHELL-BEFORE", done)
            self.assertEqual(tm.tmux("display-message", "-pt", pane, "#{alternate_on}"), "0")

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_tmux_reverse_shrink_39x7_hides_chrome_and_restores_on_rezoom(self):
        with _TmuxHarness() as tm:
            for mode, expected_height in (("dynamic", 19), ("static", 18)):
                with self.subTest(mode=mode):
                    cfg = json.dumps({"mode": mode, "rows": _make_detailed_rows(6), "default_index": 1})
                    wrapped_cmd = [
                        "/bin/sh", "-c",
                        '"$@"; echo PICKER-EXIT-$?; read -r _',
                        f"shrink-{mode}", sys.executable, "-c", RESIZE_HARNESS, str(ROOT / "lib"), cfg,
                    ]
                    pane = tm.launch_pane(
                        f"shrink-{mode}",
                        win_cols=158, win_lines=31,
                        pane_cols=39, pane_lines=7,
                        start_zoomed=True,
                        cmd=wrapped_cmd,
                    )
                    initial = tm.wait_until(
                        pane,
                        lambda s: "detail3-01" in s and "Choose an entry (v1)" in s and "Row 06" in s,
                        f"initial zoomed 158x31 {mode} picker",
                    )
                    self.assertEqual(tm.box_height(initial), expected_height)

                    # Unzoom 158x31 -> 39x7: hide header/preview/footer so candidate rows remain visible.
                    tm.tmux("resize-pane", "-Z", "-t", pane)
                    tiny = tm.wait_until(
                        pane,
                        lambda s: (
                            "Row 01" in s
                            and "Choose an entry (v1)" not in s
                            and "Choose (v1)" not in s
                            and "detail1-01" not in s
                            and "Esc 取消" not in s
                        ),
                        f"shrunk 39x7 {mode} picker",
                    )
                    self.assertIn("Row 01", tiny)
                    self.assertNotIn("detail2-01", tiny)
                    self.assertNotIn("detail3-01", tiny)
                    self.assertNotIn("Enter", tiny)

                    # Re-zoom 39x7 -> 158x31: header, 3-line preview, footer, and all rows restore cleanly.
                    tm.tmux("resize-pane", "-Z", "-t", pane)
                    restored = tm.wait_until(
                        pane,
                        lambda s: (
                            "Choose an entry (v1)" in s
                            and "detail3-01" in s
                            and "Enter 启动" in s
                            and "Row 06" in s
                        ),
                        f"rezoomed 158x31 {mode} picker",
                    )
                    self.assertEqual(tm.box_height(restored), expected_height)
                    self.assertIn("detail1-01", restored)
                    self.assertIn("detail2-01", restored)
                    self.assertIn("Esc 取消", restored)
                    for i in range(1, 7):
                        self.assertIn(f"Row {i:02d}", restored)

                    tm.tmux("send-keys", "-t", pane, "Enter")
                    done = tm.wait_until(pane, lambda s: "PICKER-EXIT-0" in s, f"{mode} exit after rezoom")
                    self.assertIn("SELECTED=r01", done)

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_tmux_tiny_pane_text_upgrades_to_fzf_on_zoom(self):
        cfg = json.dumps({
            "mode": "dynamic",
            "rows": _make_detailed_rows(6),
            "default_index": 2,
            "page_builder": True,
        })
        wrapped_cmd = [
            "/bin/sh", "-c",
            'echo SHELL-BEFORE; "$@"; echo PICKER-EXIT-$?; read -r _',
            "tiny-upgrade", sys.executable, "-c", RESIZE_HARNESS, str(ROOT / "lib"), cfg,
        ]
        with _TmuxHarness() as tm:
            for idx, (pane_cols, pane_lines) in enumerate(((39, 15), (52, 10))):
                with self.subTest(tiny_size=(pane_cols, pane_lines)):
                    pane = tm.launch_pane(
                        f"tiny-{idx}",
                        win_cols=158, win_lines=31,
                        pane_cols=pane_cols, pane_lines=pane_lines,
                        cmd=wrapped_cmd,
                    )
                    text_screen = tm.wait_until(
                        pane,
                        lambda s: "q 取消:" in s and "Row 02" in s,
                        f"text fallback at {pane_cols}x{pane_lines}",
                        join_lines=True,
                    )
                    self.assertNotIn("搜索 ›", text_screen)
                    # Text fallback stays on main screen so long menus remain scrollable in tiny panes.
                    self.assertEqual(tm.tmux("display-message", "-pt", pane, "#{alternate_on}"), "0")

                    # Zoom tiny pane -> 158x31: seamlessly upgrades to fzf on alt screen with rebuilt wide columns.
                    tm.tmux("resize-pane", "-Z", "-t", pane)
                    fzf_screen = tm.wait_until(
                        pane,
                        lambda s: (
                            "搜索 ›" in s
                            and "WIDE-HDR@158" in s
                            and "detail3-02" in s
                            and "Choose an entry (v1)" in s
                        ),
                        f"live fzf upgrade from {pane_cols}x{pane_lines}",
                    )
                    self.assertEqual(tm.tmux("display-message", "-pt", pane, "#{alternate_on}"), "1")
                    self.assertNotIn("q 取消:", fzf_screen)
                    self.assertIn("WIDE-COL", fzf_screen)
                    for i in range(1, 7):
                        self.assertIn(f"Row {i:02d}", fzf_screen)

                    tm.tmux("send-keys", "-t", pane, "Enter")
                    done = tm.wait_until(pane, lambda s: "PICKER-EXIT-0" in s, "upgraded fzf exit")
                    self.assertIn("SELECTED=r02", done)
                    self.assertIn("SHELL-BEFORE", done)
                    self.assertNotIn("搜索 ›", done)
                    self.assertEqual(tm.tmux("display-message", "-pt", pane, "#{alternate_on}"), "0")

    def test_pty_tiny_pane_partial_input_preserves_typing_and_upgrades_when_cleared(self):
        cfg = json.dumps({
            "mode": "static",
            "rows": SAMPLE_ROWS,
            "default_index": 2,
            "page_builder": True,
        })

        # 1. Partial input ("be") + zoom must NOT interrupt typing; Backspace x2 or Ctrl+U upgrades immediately.
        for label, clear_keys in (("backspace", b"\x7f\x7f"), ("ctrl-u", b"\x15")):
            with self.subTest(clear_with=label):
                p = PickerPTY(RESIZE_HARNESS, [cfg], columns=39, lines=15)
                self.addCleanup(p.close)
                p.wait_for("q 取消:")
                p.send(b"be")
                p.wait_for("be")
                time.sleep(0.08)
                p.resize(158, 31)
                os.killpg(p.proc.pid, signal.SIGWINCH)
                p.drain(0.25)
                self.assertNotIn("搜索 ›".encode("utf-8"), p.output)
                self.assertIsNone(p.proc.poll())

                p.send(clear_keys)
                p.wait_for("搜索 ›")
                p.wait_for("WIDE-HDR@158")
                p.wait_for("beta-detail")
                p.send(b"\r")
                p.finish("SELECTED=beta")

        # 2. Submitting partial input after zooming resolves the text selection cleanly without losing input.
        for prefix, suffix, expected in (
            (b"gam", b"ma\r", "SELECTED=gamma"),
            (b"3", b"\r", "SELECTED=gamma"),
        ):
            with self.subTest(submit=prefix + suffix):
                p = PickerPTY(RESIZE_HARNESS, [cfg], columns=39, lines=15)
                self.addCleanup(p.close)
                p.wait_for("q 取消:")
                p.send(prefix)
                p.wait_for(prefix.decode("utf-8"))
                time.sleep(0.08)
                p.resize(158, 31)
                os.killpg(p.proc.pid, signal.SIGWINCH)
                p.drain(0.25)
                self.assertNotIn("搜索 ›".encode("utf-8"), p.output)
                self.assertIsNone(p.proc.poll())

                p.send(suffix)
                p.finish(expected)

    def test_piped_stdout_uses_stderr_tty_size_and_prints_only_selected_key(self):
        cfg = json.dumps({
            "mode": "static",
            "rows": SAMPLE_ROWS,
            "default_index": 2,
            "raw_stdout": True,
        })

        # Tiny 39x15 stderr tty + piped stdout (like `air`): falls back to text, never 80x24 fzf.
        p_tiny = PickerPTY(RESIZE_HARNESS, [cfg], columns=39, lines=15, pipe_stdout=True)
        self.addCleanup(p_tiny.close)
        p_tiny.wait_for("q 取消:")
        p_tiny.drain(0.15)
        self.assertNotIn("搜索 ›".encode("utf-8"), p_tiny.output)
        p_tiny.send(b"3\r")
        self.assertEqual(p_tiny.finish_piped(), "gamma\n")

        # Spacious 100x24 stderr tty + piped stdout: launches fzf and prints ONLY the selected key to stdout.
        p_wide = PickerPTY(RESIZE_HARNESS, [cfg], columns=100, lines=24, pipe_stdout=True)
        self.addCleanup(p_wide.close)
        p_wide.wait_for("搜索 ›")
        p_wide.wait_for("beta-detail")
        p_wide.send(b"\r")
        self.assertEqual(p_wide.finish_piped(), "beta\n")

    def test_pty_tiny_pane_sigterm_restores_termios(self):
        cfg = json.dumps({"mode": "static", "rows": SAMPLE_ROWS, "default_index": 1})
        p = PickerPTY(RESIZE_HARNESS, [cfg], columns=39, lines=15)
        self.addCleanup(p.close)
        p.wait_for("q 取消:")
        os.kill(p.proc.pid, signal.SIGTERM)
        rc = p.proc.wait(timeout=3)
        self.assertEqual(rc, -signal.SIGTERM)
        self.assertEqual(termios.tcgetattr(p.slave), p.before)

    def test_termination_guard_registers_sigquit_and_preserves_caller_handler(self):
        # Verify SIGTERM/SIGHUP/SIGQUIT registration and custom handler preservation without firing real SIGQUIT.
        orig = signal.getsignal(signal.SIGTERM)
        orig_quit = signal.getsignal(signal.SIGQUIT)
        seen: list[int] = []

        def custom(signum, _frame):
            seen.append(signum)

        signal.signal(signal.SIGTERM, custom)
        try:
            with tui_picker._TerminationGuard():
                self.assertNotEqual(signal.getsignal(signal.SIGTERM), custom)
                self.assertNotEqual(signal.getsignal(signal.SIGQUIT), orig_quit)
                with self.assertRaises(tui_picker._TerminatedSignal) as raised:
                    signal.getsignal(signal.SIGQUIT)(signal.SIGQUIT, None)
                self.assertEqual(raised.exception.signum, signal.SIGQUIT)
            self.assertIs(signal.getsignal(signal.SIGTERM), custom)
            self.assertEqual(signal.getsignal(signal.SIGQUIT), orig_quit)
            with patch.object(os, "kill", side_effect=lambda _pid, sig: custom(sig, None)):
                tui_picker._redeliver_signal(signal.SIGTERM)
            self.assertEqual(seen, [signal.SIGTERM])
        finally:
            signal.signal(signal.SIGTERM, orig)
            signal.signal(signal.SIGQUIT, orig_quit)

    def test_pty_tiny_pane_multiline_paste_editing_split_escape_and_zwj(self):
        zwj_rows = [
            *SAMPLE_ROWS,
            {
                "key": "dev",
                "wide_summary": "👨\u200d💻 Dev Session",
                "narrow_summary": "👨\u200d💻 Dev",
                "details": "dev-detail",
                "search_text": "dev",
                "plain_label": "👨\u200d💻 Dev Session",
            },
        ]
        cfg = json.dumps({"mode": "static", "rows": zwj_rows, "default_index": 1})

        # 1. CRLF multi-line input (`invalid\r\n2\r\n`) does not inject an extra blank Enter selecting default 1.
        p1 = PickerPTY(RESIZE_HARNESS, [cfg], columns=39, lines=15)
        self.addCleanup(p1.close)
        p1.wait_for("q 取消:")
        p1.send(b"invalid\r\n2\r\n")
        p1.finish("SELECTED=beta")

        # 2. Bracketed paste mode is enabled (\x1b[?2004h) and pasted newline does NOT auto-submit.
        p2 = PickerPTY(RESIZE_HARNESS, [cfg], columns=39, lines=15)
        self.addCleanup(p2.close)
        p2.wait_for("q 取消:")
        self.assertIn(b"\x1b[?2004h", p2.output)
        p2.send(b"\x1b[200~2\r\n\x1b[201~")
        p2.drain(0.15)
        self.assertIsNone(p2.proc.poll())
        p2.send(b"\r")
        p2.finish("SELECTED=beta")

        # 3. Ctrl+W word erase, split CSI/SS3 arrow sequences, incomplete CSI aborted by Enter, and Tab/NBSP separator.
        p3 = PickerPTY(RESIZE_HARNESS, [cfg], columns=39, lines=15)
        self.addCleanup(p3.close)
        p3.wait_for("q 取消:")
        p3.send(b"junk\x17")
        p3.send(b"\x1b[")
        time.sleep(0.06)
        p3.send(b"A\x1bO")
        time.sleep(0.06)
        p3.send(b"Bbeta\tdeep\r")
        p3.finish("SELECTED=beta")

        # 4. Incomplete CSI aborted by Enter, ZWJ emoji search, and grapheme-cluster Backspace.
        p4 = PickerPTY(RESIZE_HARNESS, [cfg], columns=39, lines=15)
        self.addCleanup(p4.close)
        p4.wait_for("q 取消:")
        p4.send("👨\u200d💻\x7f👨\u200d💻\r".encode("utf-8"))
        p4.finish("SELECTED=dev")

        p5 = PickerPTY(RESIZE_HARNESS, [cfg], columns=39, lines=15)
        self.addCleanup(p5.close)
        p5.wait_for("q 取消:")
        p5.send(b"\x1b[")
        time.sleep(0.04)
        p5.send(b"\r")
        p5.finish("SELECTED=alpha")

        # 5. Disabled VEOF/VWERASE (\xff) in termios are respected (do not trigger default Ctrl+D / Ctrl+W).
        disable_cc_harness = (
            "import sys, termios\n"
            "a = termios.tcgetattr(0)\n"
            "a[6][termios.VEOF] = b'\\xff'\n"
            "if hasattr(termios, 'VWERASE'): a[6][termios.VWERASE] = b'\\xff'\n"
            "termios.tcsetattr(0, termios.TCSANOW, a)\n"
        ) + RESIZE_HARNESS
        p6 = PickerPTY(disable_cc_harness, [cfg], columns=39, lines=15)
        self.addCleanup(p6.close)
        p6.before[6][termios.VEOF] = b"\xff"
        if hasattr(termios, "VWERASE"):
            p6.before[6][termios.VWERASE] = b"\xff"
        p6.wait_for("q 取消:")
        p6.send(b"\x04")
        p6.drain(0.15)
        self.assertIsNone(p6.proc.poll())
        p6.send(b"2\r")
        p6.finish("SELECTED=beta")

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_tmux_fzf_sigterm_exits_alt_screen_and_cleans_up_child(self):
        cfg = json.dumps({"mode": "static", "rows": _make_detailed_rows(6), "default_index": 1})
        wrapped_cmd = [
            "/bin/sh", "-c",
            'echo SHELL-BEFORE; "$@"; echo PICKER-EXIT-$?; read -r _',
            "sigterm-fzf", sys.executable, "-c", RESIZE_HARNESS, str(ROOT / "lib"), cfg,
        ]
        with _TmuxHarness() as tm:
            pane = tm.launch_pane(
                "sigterm-fzf",
                win_cols=158, win_lines=31,
                pane_cols=158, pane_lines=31,
                cmd=wrapped_cmd,
            )
            tm.wait_until(pane, lambda s: "detail3-01" in s and "搜索 ›" in s, "fzf on alt screen")
            self.assertEqual(tm.tmux("display-message", "-pt", pane, "#{alternate_on}"), "1")
            pane_pid = int(tm.tmux("display-message", "-pt", pane, "#{pane_pid}"))
            py_pid = int(subprocess.check_output(["pgrep", "-P", str(pane_pid)], text=True).splitlines()[0])
            os.kill(py_pid, signal.SIGTERM)
            done = tm.wait_until(pane, lambda s: "PICKER-EXIT-" in s, "caller restored after SIGTERM")
            self.assertIn("SHELL-BEFORE", done)
            self.assertEqual(tm.tmux("display-message", "-pt", pane, "#{alternate_on}"), "0")

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_tmux_alternate_screen_off_preserves_main_screen_and_no_stty_updates_preview(self):
        cfg = json.dumps({"mode": "static", "rows": _make_detailed_rows(6), "default_index": 1})
        with _TmuxHarness() as tm:
            # 1. With tmux alternate-screen off, picker must not wipe SHELL-BEFORE via alt-screen clear.
            wrapped_cmd = [
                "/bin/sh", "-c",
                'echo SHELL-BEFORE; "$@"; echo PICKER-EXIT-$?; read -r _',
                "alt-off", sys.executable, "-c", RESIZE_HARNESS, str(ROOT / "lib"), cfg,
            ]
            pane = tm.launch_pane(
                "alt-off",
                win_cols=158, win_lines=31,
                pane_cols=39, pane_lines=15,
                cmd=["sleep", "300"],
            )
            tm.tmux("set-window-option", "-t", pane, "alternate-screen", "off")
            tm.tmux("respawn-pane", "-k", "-t", pane, *wrapped_cmd)
            tm.wait_until(pane, lambda s: "q 取消:" in s, "alt-off text mode", join_lines=True)
            tm.tmux("resize-pane", "-Z", "-t", pane)
            tm.wait_until(pane, lambda s: "搜索 ›" in s and "detail3-01" in s, "alt-off upgraded fzf")
            tm.tmux("send-keys", "-t", pane, "C-c")
            done = tm.wait_until(pane, lambda s: "PICKER-EXIT-130" in s, "alt-off exit")
            self.assertIn("SHELL-BEFORE", done)

            # 2. Without `stty` on PATH, 6-row static picker (ceiling 18) still upgrades preview on 13->32 zoom.
            fzf_bin = shutil.which("fzf")
            assert fzf_bin is not None
            with tempfile.TemporaryDirectory(prefix="no-stty-", dir="/tmp") as no_stty_dir:
                os.symlink(fzf_bin, Path(no_stty_dir) / "fzf")
                no_stty_cmd = [
                    "/usr/bin/env", f"PATH={no_stty_dir}",
                    sys.executable, "-c", RESIZE_HARNESS, str(ROOT / "lib"), cfg,
                ]
                pane2 = tm.launch_pane(
                    "no-stty",
                    win_cols=158, win_lines=32,
                    pane_cols=70, pane_lines=13,
                    cmd=no_stty_cmd,
                )
                small2 = tm.wait_until(pane2, lambda s: "detail2-01" in s, "no-stty 70x13 start")
                self.assertNotIn("detail3-01", small2)
                tm.tmux("resize-pane", "-Z", "-t", pane2)
                zoomed2 = tm.wait_until(
                    pane2,
                    lambda s: "detail3-01" in s and "Row 06" in s,
                    "no-stty 158x32 zoomed preview",
                )
                self.assertEqual(tm.box_height(zoomed2), 18)
                tm.tmux("send-keys", "-t", pane2, "C-c")


if __name__ == "__main__":
    unittest.main()

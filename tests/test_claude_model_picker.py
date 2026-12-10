"""Exercise the real fzf UI in a PTY without starting Claude or calling an API."""

import fcntl
import io
import json
import os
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
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "integrations/claude"
sys.path.insert(0, str(SCRIPTS))
import model_picker

OPTIONS = [
    {"model": "gpt-sol", "label": "GPT Sol", "description": "上下文 500K · Codex"},
    {"model": "kimi-pro", "label": "Kimi Pro"},
    {"model": "grok-fast", "label": "Grok Fast"},
    {"model": "j-k-special", "label": "J/K Special"},
]
TEST_LEVELS = ["low", "medium", "high", "xhigh", "max"]
MODELS = {
    "gpt-sol": {"context_tokens": 500_000, "billing_source": "OpenAI Codex 订阅", "effort_levels": TEST_LEVELS},
    "kimi-pro": {"context_tokens": 1_048_576, "billing_source": "Kimi Code 额度",
                 "default_effort": "max", "effort_levels": TEST_LEVELS},
    "grok-fast": {"context_tokens": 500_000, "billing_source": "Grok Build 额度", "effort_levels": TEST_LEVELS},
    "j-k-special": {"context_tokens": 500_000, "billing_source": "测试", "effort_levels": TEST_LEVELS},
}
HARNESS = """
import json, sys
sys.path.insert(0, sys.argv[1])
from model_picker import select_model
try:
    selected = select_model(json.loads(sys.argv[2]), json.loads(sys.argv[3]), sys.argv[4])
    print('SELECTED=' + selected, flush=True)
except KeyboardInterrupt:
    print('CANCELLED', flush=True)
    raise SystemExit(130)
"""
EFFORT_HARNESS = """
import json, sys
sys.path.insert(0, sys.argv[1])
from model_picker import select_model_and_effort
cfg = json.loads(sys.argv[2])
try:
    sel = select_model_and_effort(
        cfg['options'],
        cfg['models'],
        cfg['default'],
        settings=cfg.get('settings'),
        extra=cfg.get('extra'),
        cli_effort=cfg.get('cli_effort'),
        remembered_efforts=cfg.get('remembered_efforts'),
        remembered_base_efforts=cfg.get('remembered_base_efforts'),
        is_resume=cfg.get('is_resume', False),
    )
    print('RESULT=' + json.dumps({
        'model': sel.model,
        'effort': sel.effort,
        'effort_source': sel.effort_source,
        'explicit_effort': sel.explicit_effort,
        'base_effort': sel.base_effort,
    }), flush=True)
except KeyboardInterrupt:
    print('CANCELLED', flush=True)
    raise SystemExit(130)
"""

SLOW_RENDER = r"""
import atexit, io, sys, time

if sys.argv[1:3] == ["--_picker-helper", "render"]:
    terminal = sys.stdout
    sys.stdout = io.StringIO()

    @atexit.register
    def stream_render():
        # fzf receives the header and four rows before the current model arrives.
        records = sys.stdout.getvalue().split("\0", 5)
        terminal.write("\0".join(records[:5]) + "\0")
        terminal.flush()
        time.sleep(0.35)
        terminal.write(records[5])
        terminal.flush()
        time.sleep(0.35)
"""


class PickerPTY:
    def __init__(
        self,
        columns=100,
        lines=30,
        default="grok-fast",
        extra_env=None,
        *,
        options=None,
        models=None,
        effort_mode=False,
        extra_cfg=None,
    ):
        self.default = default
        self.master, self.slave = pty.openpty()
        self.resize(columns, lines)
        self.before = termios.tcgetattr(self.slave)
        env = dict(os.environ, TERM="xterm-256color")
        for key in ("LINES", "COLUMNS"):
            env.pop(key, None)
        env.update(extra_env or {})
        use_options = OPTIONS if options is None else options
        use_models = MODELS if models is None else models
        if effort_mode:
            cfg = {"options": use_options, "models": use_models, "default": default}
            if extra_cfg:
                cfg.update(extra_cfg)
            cmd = [sys.executable, "-c", EFFORT_HARNESS, str(SCRIPTS), json.dumps(cfg)]
        else:
            cmd = [
                sys.executable, "-c", HARNESS, str(SCRIPTS),
                json.dumps(use_options), json.dumps(use_models), default,
            ]
        self.proc = subprocess.Popen(
            cmd,
            stdin=self.slave, stdout=self.slave, stderr=self.slave,
            env=env, start_new_session=True,
        )
        self.output = b""
        self.control_tail = b""

    def resize(self, columns, lines):
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))
        if hasattr(self, "proc"):
            self.output = b""
            os.killpg(self.proc.pid, signal.SIGWINCH)

    def wait_for(self, text, timeout=5):
        target = text.encode()
        deadline = time.monotonic() + timeout
        while target not in self.output:
            if time.monotonic() >= deadline:
                raise AssertionError(f"UI did not show {text!r}: {self.output[-600:]!r}")
            if select.select([self.master], [], [], .05)[0]:
                chunk = os.read(self.master, 65536)
                # Inline fzf asks the terminal for its cursor position. A PTY
                # alone is not a terminal emulator, so reply as the emulator.
                pending = self.control_tail + chunk
                for _ in range(pending.count(b"\x1b[6n")):
                    os.write(self.master, b"\x1b[1;1R")
                self.control_tail = pending[-3:]
                self.output += chunk
            elif self.proc.poll() is not None:
                raise AssertionError(f"UI exited early: {self.output[-600:]!r}")

    def send(self, keys):
        self.output = b""
        os.write(self.master, keys)

    def ready(self):
        self.wait_for(self.default)

    def finish(self, expected, code=0):
        self.wait_for(expected)
        if self.proc.wait(timeout=3) != code:
            raise AssertionError("Unexpected exit code")
        if termios.tcgetattr(self.slave) != self.before:
            raise AssertionError("Terminal settings were not restored")

    def finish_result(self):
        self.wait_for("RESULT=")
        self.wait_for("\n")
        deadline = time.monotonic() + 3
        while b"\n" not in self.output.partition(b"RESULT=")[2]:
            if time.monotonic() >= deadline:
                raise AssertionError(f"Incomplete RESULT line: {self.output[-400:]!r}")
            if select.select([self.master], [], [], .05)[0]:
                self.output += os.read(self.master, 65536)
        if self.proc.wait(timeout=3) != 0:
            raise AssertionError("Unexpected exit code")
        if termios.tcgetattr(self.slave) != self.before:
            raise AssertionError("Terminal settings were not restored")
        raw = self.output.partition(b"RESULT=")[2].splitlines()[0].decode()
        return json.loads(raw)

    def close(self):
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(timeout=3)
        os.close(self.master)
        os.close(self.slave)


@unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
class InteractivePickerTests(unittest.TestCase):
    def picker(self, **kwargs):
        picker = PickerPTY(**kwargs)
        self.addCleanup(picker.close)
        picker.ready()
        return picker

    def test_enter_launches_highlighted_default_immediately_and_restores_terminal(self):
        picker = self.picker()
        picker.send(b"\r")
        picker.finish("SELECTED=grok-fast")

    def test_arrow_changes_selection_and_enter_launches(self):
        picker = self.picker()
        picker.send(b"\x1b[A")
        picker.wait_for("kimi-pro")
        picker.send(b"\r")
        picker.finish("SELECTED=kimi-pro")

    def test_ctrl_j_and_ctrl_k_move_selection(self):
        picker = self.picker()
        picker.send(b"\x0b")
        picker.wait_for("kimi-pro")
        picker.send(b"\x0a")
        picker.wait_for("grok-fast")
        picker.send(b"\r")
        picker.finish("SELECTED=grok-fast")

    def test_navigation_wraps_at_both_ends(self):
        for key, default, expected in (
            (b"\x0a", "j-k-special", "gpt-sol"),
            (b"\x0b", "gpt-sol", "j-k-special"),
            (b"\x1b[B", "j-k-special", "gpt-sol"),
            (b"\x1b[A", "gpt-sol", "j-k-special"),
        ):
            with self.subTest(key=key):
                picker = self.picker(default=default)
                picker.send(key + b"\r")
                picker.finish("SELECTED=" + expected)

    def test_navigation_wraps_within_filtered_results(self):
        for key, default, expected in (
            (b"\x0a", "j-k-special", "kimi-pro"),
            (b"\x0b", "kimi-pro", "j-k-special"),
            (b"\x1b[B", "j-k-special", "kimi-pro"),
            (b"\x1b[A", "kimi-pro", "j-k-special"),
        ):
            with self.subTest(key=key):
                picker = self.picker(default=default)
                picker.send(b"!sol")
                picker.wait_for("3/4")
                # Search updates can move the cursor; page to the boundary first.
                picker.send(b"\x1b[6~" if default == "j-k-special" else b"\x1b[5~")
                picker.wait_for(default)
                picker.send(key + b"\r")
                picker.finish("SELECTED=" + expected)

    def test_search_accepts_j_k_and_slash_as_text_and_launches_on_single_enter(self):
        picker = self.picker()
        picker.send(b"j/k")
        picker.wait_for("j-k-special")
        picker.send(b"\r")
        picker.finish("SELECTED=j-k-special")

    def test_escape_clears_query_first_then_aborts_when_empty(self):
        picker = self.picker()
        picker.send(b"pro")
        picker.wait_for("kimi-pro")
        picker.send(b"\x1b")
        picker.wait_for("4/4")
        self.assertIsNone(picker.proc.poll())
        picker.send(b"\x1b")
        picker.finish("CANCELLED", 130)

    def test_escape_clears_query_and_allows_immediate_re_search(self):
        picker = self.picker()
        picker.send(b"pro")
        picker.wait_for("kimi-pro")
        picker.send(b"\x1b")
        picker.wait_for("4/4")
        picker.send(b"j/k")
        picker.wait_for("j-k-special")
        picker.send(b"\r")
        picker.finish("SELECTED=j-k-special")

    def test_ctrl_u_clears_query_and_keeps_picker_open(self):
        picker = self.picker()
        picker.send(b"pro")
        picker.wait_for("kimi-pro")
        picker.send(b"\x15")
        picker.wait_for("4/4")
        picker.send(b"j/k")
        picker.wait_for("j-k-special")
        picker.send(b"\r")
        picker.finish("SELECTED=j-k-special")

    def test_ctrl_u_on_empty_query_is_safe_noop(self):
        picker = self.picker()
        picker.send(b"\x15\x0b")
        picker.wait_for("kimi-pro")
        picker.send(b"\r")
        picker.finish("SELECTED=kimi-pro")

    def test_escape_clears_no_results_and_recovers(self):
        picker = self.picker()
        picker.send(b"zzzzzz")
        picker.wait_for("没有匹配的模型")
        picker.send(b"\r")
        time.sleep(.1)
        self.assertIsNone(picker.proc.poll())
        picker.send(b"\x1b")
        picker.wait_for("4/4")
        picker.send(b"sol")
        picker.wait_for("gpt-sol")
        picker.send(b"\r")
        picker.finish("SELECTED=gpt-sol")

    def test_search_and_bracketed_paste_launches_on_single_enter(self):
        picker = self.picker()
        picker.send(b"\x1b[200~Kimi Pro\x1b[201~")
        picker.wait_for("kimi-pro")
        picker.send(b"\r")
        picker.finish("SELECTED=kimi-pro")

    def test_mouse_selects_the_clicked_row(self):
        picker = self.picker()
        # With header-first + persistent search prompt + column header, Kimi Pro is on row 7.
        picker.send(b"\x1b[<0;12;7M\x1b[<0;12;7m")
        picker.wait_for("kimi-pro")
        picker.send(b"\r")
        picker.finish("SELECTED=kimi-pro")

    def test_escape_on_empty_query_and_ctrl_c_cancel_and_restore_terminal(self):
        for key in (b"\x1b", b"\x03"):
            with self.subTest(key=key):
                picker = self.picker()
                picker.send(key)
                picker.finish("CANCELLED", 130)

    def test_ctrl_c_cancels_even_with_active_query(self):
        picker = self.picker()
        picker.send(b"kimi")
        picker.wait_for("kimi-pro")
        picker.send(b"\x03")
        picker.finish("CANCELLED", 130)

    def test_narrow_terminal_and_resize(self):
        picker = self.picker(columns=48, lines=18)
        picker.resize(100, 30)
        picker.wait_for("用量来源")
        picker.wait_for("Ctrl+T 展开")
        picker.send(b"kimi")
        picker.wait_for("kimi-pro")
        picker.resize(48, 18)
        picker.wait_for("Esc 清空 · Enter")
        picker.send(b"\r")
        picker.finish("SELECTED=kimi-pro")

    def test_resize_reflows_filtered_models_and_keeps_highlight_and_effort(self):
        label = "Northern Lights Observatory Reference Edition Model"
        options = [
            {"model": "other", "label": "Other"},
            {"model": "sample-one", "label": "First sample"},
            {"model": "sample-two", "label": label},
        ]
        models = {opt["model"]: {"context_tokens": 500_000, "billing_source": "Local catalog",
                                  "effort_levels": ["low", "medium"]} for opt in options}
        for no_socket in ("0", "1"):
            with self.subTest(no_socket=no_socket):
                picker = self.picker(
                    columns=79, default="other", options=options, models=models, effort_mode=True,
                    extra_env={"AIPANE_PICKER_NO_SOCKET": no_socket, "NO_COLOR": "1"},
                )
                picker.send(b"sample")
                picker.wait_for("2/3")
                picker.send(b"\x1b[B")
                picker.wait_for("sample-two")
                picker.send(b"\x1b[C")
                picker.wait_for("[LOW]")
                picker.resize(158, 30)
                picker.wait_for(label)
                picker.wait_for("模型" + " " * (len(label) - 2) + "推理")
                picker.wait_for("2/3")
                picker.send(b"\x1b[C")
                picker.wait_for("[MED]")
                picker.wait_for(label)
                picker.resize(79, 30)
                picker.wait_for("用量来源")
                picker.wait_for("Ctrl+C 取消")
                picker.send(b"\r")
                result = picker.finish_result()
                self.assertEqual((result["model"], result["effort"]), ("sample-two", "medium"))

    def test_resize_keeps_effort_filter_when_the_wide_effort_bar_disappears(self):
        picker = self.picker(columns=158, default="gpt-sol")
        picker.send(b"max")
        picker.wait_for("4/4")
        picker.send(b"\x1b[B")
        picker.wait_for("kimi-pro")
        picker.resize(52, 25)
        picker.wait_for("Esc 清空 · Enter")
        picker.wait_for("4/4")
        picker.send(b"\r")
        picker.finish("SELECTED=kimi-pro")

    def test_resize_keeps_manual_and_automatic_flat_views(self):
        for manual, no_socket in ((False, "0"), (True, "1")):
            with self.subTest(manual=manual, no_socket=no_socket):
                picker = self.picker(
                    columns=52, effort_mode=True,
                    extra_env={"AIPANE_PICKER_NO_SOCKET": no_socket},
                )
                if manual:
                    picker.send(b"\x14")
                    picker.wait_for("Claude Code · 全部档位")
                picker.send(b"\x1b[200~grok low\x1b[201~")
                picker.wait_for("1/24")
                picker.wait_for("grok-fast")
                picker.wait_for("[LOW]")
                picker.resize(158, 30)
                picker.wait_for("用量来源")
                picker.wait_for("1/24")
                picker.send(b"\r")
                result = picker.finish_result()
                self.assertEqual((result["model"], result["effort"]), ("grok-fast", "low"))

    def test_streamed_resize_updates_the_header_and_keeps_a_late_selection(self):
        options = [{"model": f"route-{i:03}", "label": f"Northern Lights Observatory Reference Model {i:03}"}
                   for i in range(120)]
        options[0]["model"] = "pair-first"
        options[-2]["model"] = "pair-late"
        models = {option["model"]: {"context_tokens": 500_000, "billing_source": "Local subscription catalog",
                                    "effort_levels": ["low", "medium"], "default_effort": "medium"}
                  for option in options}
        default = options[-2]
        with tempfile.TemporaryDirectory() as hook_dir:
            Path(hook_dir, "sitecustomize.py").write_text(SLOW_RENDER, encoding="utf-8")
            for flat in (False, True):
                with self.subTest(flat=flat):
                    picker = self.picker(
                        columns=52, options=options, models=models,
                        default=options[0]["model"] if flat else default["model"], effort_mode=True,
                        extra_env={"PYTHONPATH": hook_dir, "AIPANE_PICKER_NO_SOCKET": "1", "NO_COLOR": "1"},
                    )
                    if flat:
                        picker.send(b"\x14")
                        picker.wait_for("Claude Code · 全部档位")
                        picker.wait_for("360/360")
                        picker.send(b"\x1b[200~pair medium\x1b[201~")
                        picker.wait_for("2/360")
                        picker.wait_for(default["model"])
                    picker.resize(158, 30)
                    picker.wait_for("模型" + " " * (len(default["label"]) - 2) + "推理")
                    picker.wait_for(default["label"])
                    picker.send(b"\r")
                    result = picker.finish_result()
                    self.assertEqual((result["model"], result["effort"]), (default["model"], "medium"))

    def test_tiny_pane_text_fallback_upgrades_to_wide_fzf_on_zoom(self):
        label = "Northern Lights Observatory Reference Edition Model"
        options = [
            {"model": "other", "label": "Other"},
            {"model": "sample-one", "label": label},
        ]
        models = {
            "other": {"context_tokens": 200_000, "billing_source": "Alpha", "effort_levels": ["low", "high"]},
            "sample-one": {
                "context_tokens": 500_000,
                "billing_source": "Local subscription catalog",
                "effort_levels": ["low", "medium", "high"],
                "default_effort": "medium",
            },
        }
        picker = PickerPTY(columns=39, lines=15, default="sample-one", options=options, models=models)
        self.addCleanup(picker.close)
        picker.wait_for("q 取消:")
        self.assertNotIn("搜索 ›".encode("utf-8"), picker.output)
        picker.resize(158, 31)
        picker.wait_for("搜索 ›")
        picker.wait_for("用量来源")
        picker.wait_for(label)
        picker.send(b"\r")
        picker.finish("SELECTED=sample-one")

    def test_global_fzf_options_cannot_auto_accept_or_replace_choices(self):
        picker = self.picker(extra_env={"FZF_DEFAULT_OPTS": "--filter=wrong --bind=start:accept",
                                       "FZF_DEFAULT_OPTS_FILE": "/does/not/exist"})
        picker.send(b"\r")
        picker.finish("SELECTED=grok-fast")

    def test_arrow_keys_step_effort_on_empty_query_and_clamp_boundaries(self):
        picker = self.picker(effort_mode=True, default="grok-fast")
        # Already at left boundary ("default"): Left clamps cleanly with no wrap to max.
        picker.send(b"\x1b[D")
        time.sleep(0.15)
        # Step right twice: default -> low -> medium, then left once -> low.
        picker.send(b"\x1b[C")
        picker.wait_for("[LOW]")
        picker.send(b"\x1b[C")
        picker.wait_for("[MED]")
        picker.send(b"\x1b[D")
        picker.wait_for("[LOW]")
        picker.send(b"\r")
        res = picker.finish_result()
        self.assertEqual(res["model"], "grok-fast")
        self.assertEqual(res["effort"], "low")
        self.assertTrue(res["explicit_effort"])
        self.assertEqual(res["effort_source"], "manual")
        self.assertIn("推理 low".encode(), picker.output)

    def test_arrow_keys_step_effort_with_active_filter_query(self):
        picker = self.picker(effort_mode=True, default="grok-fast")
        picker.send(b"kimi")
        picker.wait_for("kimi-pro")
        # kimi-pro starts at route default "max"; Left steps to xhigh even while filtered.
        picker.send(b"\x1b[D")
        picker.wait_for("[XH]")
        # Stepping Right past max clamps at max (never wraps to default).
        picker.send(b"\x1b[C")
        picker.wait_for("[MAX]")
        picker.send(b"\x1b[C")
        time.sleep(0.15)
        picker.send(b"\x1b[D")
        picker.wait_for("[XH]")
        picker.send(b"\r")
        res = picker.finish_result()
        self.assertEqual(res["model"], "kimi-pro")
        self.assertEqual(res["effort"], "xhigh")
        self.assertTrue(res["explicit_effort"])

    def test_auto_flat_on_effort_token_while_multi_word_model_names_stay_in_model_view(self):
        options = [
            {"model": "kimi-pro", "label": "Kimi Pro"},
            {"model": "kimi-highspeed", "label": "Kimi Pro Highspeed"},
            {"model": "qwen3.8-max", "label": "Qwen 3.8 Max"},
            {"model": "gpt-sol", "label": "GPT Sol"},
        ]
        models = {
            "kimi-pro": {"context_tokens": 1_048_576, "billing_source": "Kimi", "effort_levels": ["high"]},
            "kimi-highspeed": {"context_tokens": 1_048_576, "billing_source": "Kimi", "effort_levels": ["high"]},
            "qwen3.8-max": {"context_tokens": 1_000_000, "billing_source": "百炼", "effort_levels": ["low"]},
            "gpt-sol": {"context_tokens": 500_000, "billing_source": "Codex", "effort_levels": ["low"]},
        }
        # Two-word model name "gpt sol" stays in model view and Left/Right still steps.
        picker = self.picker(effort_mode=True, options=options, models=models, default="kimi-pro")
        picker.send(b"gpt sol")
        picker.wait_for("gpt-sol")
        picker.send(b"\x1b[C")
        picker.wait_for("[LOW]")
        picker.send(b"\r")
        res = picker.finish_result()
        self.assertEqual((res["model"], res["effort"]), ("gpt-sol", "low"))

        # "qwen max" matches model name "Qwen 3.8 Max" and stays in model view.
        picker = self.picker(effort_mode=True, options=options, models=models, default="kimi-pro")
        picker.send(b"qwen max")
        picker.wait_for("qwen3.8-max")
        picker.send(b"\x1b[C")
        picker.wait_for("[LOW]")
        picker.send(b"\r")
        res = picker.finish_result()
        self.assertEqual((res["model"], res["effort"]), ("qwen3.8-max", "low"))

        # "kimi high" triggers auto-flat even though "Kimi Pro Highspeed" exists.
        picker = self.picker(effort_mode=True, options=options, models=models, default="kimi-pro")
        picker.send(b"kimi high")
        picker.wait_for("全部档位")
        picker.wait_for("[HIGH]")
        picker.send(b"\r")
        res = picker.finish_result()
        self.assertEqual((res["model"], res["effort"], res["explicit_effort"]), ("kimi-pro", "high", True))

    def test_hidden_search_text_matches_in_wide_and_narrow_views(self):
        options = [
            {"model": "gpt-sol", "label": "GPT Sol"},
            {"model": "gcp/gemini-4-argon", "label": "Gemini 4 Argon"},
        ]
        models = {
            "gpt-sol": {"context_tokens": 500_000, "billing_source": "OpenAI Codex 订阅"},
            "gcp/gemini-4-argon": {"context_tokens": 1_048_576, "billing_source": "Google Cloud"},
        }
        for cols in (100, 48):
            with self.subTest(cols=cols):
                picker = self.picker(
                    columns=cols, lines=18, effort_mode=True,
                    options=options, models=models, default="gpt-sol",
                )
                picker.send(b"gcp")
                picker.wait_for("gcp/gemini-4-argon")
                picker.send(b"\r")
                res = picker.finish_result()
                self.assertEqual(res["model"], "gcp/gemini-4-argon")

                picker = self.picker(
                    columns=cols, lines=18, effort_mode=True,
                    options=options, models=models, default="gcp/gemini-4-argon",
                )
                picker.send(b"codex")
                picker.wait_for("gpt-sol")
                picker.send(b"\r")
                res = picker.finish_result()
                self.assertEqual(res["model"], "gpt-sol")

    def test_layered_escape_clears_query_then_collapses_flat_then_aborts(self):
        picker = self.picker(effort_mode=True, default="grok-fast")
        # Open manual flat view via Ctrl+T.
        picker.send(b"\x14")
        picker.wait_for("全部档位")
        # Type query inside flat view.
        picker.send(b"kimi")
        picker.wait_for("kimi-pro")
        # 1st Esc clears query, remains in flat view.
        picker.send(b"\x1b")
        picker.wait_for("Esc 返回")
        self.assertIsNone(picker.proc.poll())
        # 2nd Esc collapses flat view back to model view.
        picker.send(b"\x1b")
        picker.wait_for("选择模型")
        picker.wait_for("←/→ 调档")
        self.assertIsNone(picker.proc.poll())
        # 3rd Esc aborts.
        picker.send(b"\x1b")
        picker.finish("CANCELLED", 130)

    def test_subprocess_helper_fallback_steps_effort_without_socket(self):
        picker = self.picker(
            effort_mode=True,
            default="grok-fast",
            extra_env={"AIPANE_PICKER_NO_SOCKET": "1"},
        )
        picker.send(b"\x1b[C")
        picker.wait_for("[LOW]")
        picker.send(b"\r")
        res = picker.finish_result()
        self.assertEqual((res["model"], res["effort"], res["explicit_effort"]), ("grok-fast", "low", True))

    def test_custom_effort_levels_and_fixed_model_behave_cleanly(self):
        options = [
            {"model": "fixed-m", "label": "Fixed Model"},
            {"model": "short-m", "label": "Short Levels"},
        ]
        models = {
            "fixed-m": {"context_tokens": 200_000, "billing_source": "Local", "effort_levels": []},
            "short-m": {"context_tokens": 200_000, "billing_source": "Local", "effort_levels": ["low", "high"]},
        }
        picker = self.picker(effort_mode=True, options=options, models=models, default="fixed-m")
        picker.send(b"\x1b[C")
        time.sleep(0.15)
        picker.send(b"\r")
        res = picker.finish_result()
        self.assertEqual((res["model"], res["effort"], res["effort_source"]), ("fixed-m", None, "fixed"))

        picker = self.picker(effort_mode=True, options=options, models=models, default="short-m")
        picker.send(b"\x1b[C")
        picker.wait_for("[LOW]")
        picker.send(b"\x1b[C")
        picker.wait_for("[HIGH]")
        picker.send(b"\x1b[C")
        time.sleep(0.15)
        picker.send(b"\r")
        res = picker.finish_result()
        self.assertEqual((res["model"], res["effort"]), ("short-m", "high"))


class TextPickerTests(unittest.TestCase):
    def pick(self, text, default="grok-fast"):
        with patch("sys.stdin", io.StringIO(text)), patch("sys.stderr", io.StringIO()):
            return model_picker.select_with_text(OPTIONS, MODELS, default)

    def test_default_number_and_name(self):
        self.assertEqual(self.pick("\n"), "grok-fast")
        self.assertEqual(self.pick("2\n"), "kimi-pro")
        self.assertEqual(self.pick("kimi\n"), "kimi-pro")

    def test_text_resolver_supports_inline_model_and_effort(self):
        options = [
            {"model": "kimi-k3", "label": "Kimi K3"},
            {"model": "qwen3.8-max", "label": "Qwen 3.8 Max"},
        ]
        models = {
            "kimi-k3": {"context_tokens": 1_048_576, "billing_source": "Kimi", "effort_levels": ["high", "xhigh"]},
            "qwen3.8-max": {"context_tokens": 1_000_000, "billing_source": "百炼", "effort_levels": ["high"]},
        }
        entries = model_picker._build_entries(options, models)
        session = model_picker.ClaudePickerSession(entries, "kimi-k3", color=False)
        self.assertEqual(session.resolve_text_input("1 high"), "v:1:high")
        self.assertEqual(session.resolve_text_input("kimi xh"), "v:1:xhigh")
        # "qwen max" matches model name directly, not effort override.
        self.assertIsNone(session.resolve_text_input("qwen max"))
        self.assertEqual(session.resolve_text_input("qwen max high"), "v:2:high")

    def test_flat_view_offers_only_declared_native_levels_and_rejects_stale_keys(self):
        routes = {
            "known": {"effort_levels": ["high", "off", "minimal", "low", "high", "ultracode"],
                      "default_effort": "max"},
            "one": {"default_effort": "medium"},
            "unknown": {},
            "malformed": {"effort_levels": "all"},
            "fixed": {"effort_levels": [], "default_effort": "max"},
        }
        models = {model: {"context_tokens": 100_000, **route} for model, route in routes.items()}
        entries = model_picker._build_entries([{"model": model} for model in routes], models,
                                              cli_effort="xhigh", settings={"effortLevel": "max"})
        session = model_picker.ClaudePickerSession(entries, "known", color=False)
        self.assertEqual([row.key for row in session.build_page("flat").rows], [
            "v:1:default", "v:1:low", "v:1:high", "v:2:default", "v:2:medium",
            "v:3:default", "v:4:default", "v:5:",
        ])
        self.assertIsNone(session.resolve_text_input("1 max"))
        with self.assertRaises(ValueError):
            session.resolve_selection("v:1:max")
        self.assertEqual(session.resolve_selection("m:3").effort_source, "auto")
        self.assertEqual(session.resolve_selection("m:5").effort_source, "fixed")

    def test_eof_and_q_cancel(self):
        for value in ("", "q\n"):
            with self.assertRaises(KeyboardInterrupt):
                self.pick(value)

    def test_invalid_input_retries(self):
        self.assertEqual(self.pick("unknown\n2\n"), "kimi-pro")

    def test_no_choices_cannot_launch(self):
        with self.assertRaisesRegex(ValueError, "没有找到"):
            model_picker.select_model([], MODELS, "grok-fast")

    def test_labels_cannot_inject_terminal_controls_or_split_records(self):
        options = [{"model": "gpt-sol", "label": "模型\x1b[2J\t\x00\n$(touch /tmp/never)"}]
        colored = model_picker.picker_records(options, MODELS, "gpt-sol", color=True)
        self.assertEqual(colored.count("\0"), 2)
        self.assertNotIn("\x1b[2J", colored)
        self.assertEqual(colored.split("\0")[1].count("\t"), 4)

        plain = model_picker.picker_records(options, MODELS, "gpt-sol", color=False)
        self.assertEqual(plain.count("\0"), 2)
        self.assertNotIn("\x1b", plain)
        self.assertEqual(plain.split("\0")[1].count("\t"), 4)

    def test_responsive_wide_and_narrow_widths_never_overflow(self):
        options = [
            {"model": "openrouter/claude-sonnet-5.5", "label": "Claude Sonnet 5.5 · OpenRouter"},
            {"model": "minimax-m4", "label": "MiniMax M4"},
        ]
        models = {
            "openrouter/claude-sonnet-5.5": {"context_tokens": 1_000_000, "billing_source": "OpenRouter API"},
            "minimax-m4": {
                "context_tokens": 1_000_000,
                "auto_compact_window": 524_288,
                "billing_source": "MiniMax M Plan（中国区）",
                "default_effort": "high",
            },
        }
        entries = model_picker._build_entries(options, models)
        self.assertLessEqual(model_picker.cell_width(model_picker.GHOST_TEXT), 27)
        for hint in (
            model_picker.EMPTY_HINT_NARROW,
            model_picker.ACTIVE_HINT_NARROW,
            model_picker.FLAT_EMPTY_HINT_NARROW,
            model_picker.FLAT_ACTIVE_HINT_NARROW,
        ):
            self.assertLessEqual(model_picker.cell_width(hint), 36)
        for cols in (78, 80, 90, 100, 120):
            session = model_picker.ClaudePickerSession(entries, "minimax-m4", columns=cols, color=False)
            for view in ("model", "flat"):
                page = session.build_page(view)
                self.assertLessEqual(model_picker.cell_width(page.header_wide), cols - 8)
                self.assertLessEqual(model_picker.cell_width(page.header_narrow), 36)
                for row in page.rows:
                    self.assertLessEqual(model_picker.cell_width(row.wide_summary), cols - 8)
                    self.assertLessEqual(model_picker.cell_width(row.narrow_summary), 36)
            if cols >= 120:
                page = session.build_page("model")
                self.assertIn("MiniMax M Plan（中国区）", page.rows[1].wide_summary)
                self.assertIn("压缩 512K", page.rows[1].details)

    def test_full_model_effort_source_and_context_use_available_cells(self):
        name = "Claude 企业研究工作区 Extended Preview"
        source = "OpenRouter 企业订阅额度（亚太工作区）"
        models = {"preview": {"billing_source": source, "context_tokens": 1_234_567,
                              "default_effort": "high", "effort_levels": ["low", "high"]}}
        entries = model_picker._build_entries([{"model": "preview", "label": name}], models)
        for cols in (44, 76, 78, 158):
            for view in ("model", "flat"):
                with self.subTest(columns=cols, view=view):
                    session = model_picker.ClaudePickerSession(entries, "preview", columns=cols,
                                                               color=False, default_badge="上次使用")
                    page = session.build_page(view)
                    row = page.rows[page.default_index - 1]
                    summary = row.narrow_summary if cols < 78 else row.wide_summary
                    self.assertLessEqual(model_picker.cell_width(summary), cols - 8)
                    self.assertIn("[HIGH]", summary)
                    self.assertIn("1.23457M", summary)
                    if cols in (76, 158):
                        self.assertIn(name, summary)
                    if cols == 158:
                        self.assertIn(source, summary)
                        self.assertIn("上次使用", summary)
                        if view == "model":
                            self.assertIn("默认 · low · [HIGH]", summary)
                    elif cols < 78:
                        self.assertNotIn("OpenRouter", summary)

    def test_symlink_import_finds_shared_tui_picker(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            link = Path(td) / "model_picker.py"
            link.symlink_to(SCRIPTS / "model_picker.py")
            res = subprocess.run(
                [sys.executable, "-c", f"import sys; sys.path.insert(0, {td!r}); import model_picker; print(model_picker.tui_picker.__file__)"],
                capture_output=True, text=True, check=True, timeout=5,
            )
            self.assertIn("lib/tui_picker.py", res.stdout)


if __name__ == "__main__":
    unittest.main()

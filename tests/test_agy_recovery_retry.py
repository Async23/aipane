"""Exercise automatic and pending retries against an isolated interactive agy substitute."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from agy_sessions import AgyIntegration, _write

SID = "66666666-1111-4222-8333-444444444444"
OTHER = "bbbbbbbb-1111-4222-8333-444444444444"
MODEL = "Gemini 4 Neon (High)"
HINT = "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"


def report_fixture():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--agent")
    parser.add_argument("--conversation", required=True)
    args = parser.parse_args(sys.argv[2:])
    root = Path(os.environ["HOME"])
    launches = root / "launches"
    first = not launches.exists()
    scenario = json.loads((root / "scenario").read_text()) if first else {}
    payload = {"cwd": str(Path.cwd()), "conversation_id": args.conversation,
               "agent_state": "idle", "model": {"id": args.model}, "cycle_mode": args.mode,
               "agent": {"name": args.agent or ""},
               **scenario.get("status", {})}
    integration = AgyIntegration()
    record, _ = integration.status(payload)
    if record is None:
        raise RuntimeError("fixture did not publish as the foreground agy")
    if scenario.get("record"):
        _write(integration.path, {**record, **scenario["record"]})
    with launches.open("a") as stream:
        print(json.dumps([args.conversation, args.model, args.mode, str(Path.cwd()), record["pid"]]), file=stream)
    border_prefix = scenario.get("border_prefix", "")
    border = border_prefix + ("─" * 80)
    if scenario.get("raw_screen") is not None:
        raw_screen = scenario["raw_screen"]
        hide = "\033[?25l" if scenario.get("hide_cursor") else ""
        row_col = scenario.get("cursor_pos", "1;1")
        print(f"\033[2J\033[H{hide}{raw_screen}\033[{row_col}H", end="", flush=True)
        return
    prompt = scenario.get("prompt", ">")
    if scenario.get("swarm_bar"):
        rendered = f"{border}\r\n{prompt}\r\n{border}\r\n{scenario['swarm_bar']}\r\n{border}\r\nSession: {SID}"
    else:
        rendered = f"{border}\r\n{prompt}\r\n{border}\r\nSession: {SID}"
    if scenario.get("modal"):
        rendered += "\r\n> /exit (quit)   Exit the CLI"
    # Native agy leaves a visible cursor immediately after the prompt marker.
    # The modal moves it to the selected menu item.
    cursor_row = 5 if scenario.get("modal") else 2
    print(f"\033[2J\033[H{rendered}\033[{cursor_row};3H", end="", flush=True)


class AgyRecoveryRetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.cwd = self.home / "saved project's #1"
        self.cwd.mkdir()
        self.tmux = [shutil.which("tmux"), "-S", str(self.home / "tmux.sock")]
        self.env = dict(os.environ, HOME=str(self.home), ZDOTDIR=str(self.home),
                        AIPANE_STATE_DIR=str(self.home / "state"), AIPANE_TMUX=shlex.join(self.tmux),
                        AIPANE_BIND_COMMAND="/usr/bin/true", TEST_INPUTS=str(self.home / "inputs"),
                        AI_RESTORE_VERIFY_TIMEOUT="0.65",
                        AI_RESTORE_VERIFY_STABILITY="0.03", AI_RESTORE_POLL_INTERVAL="0.02",
                        AI_RESTORE_LAUNCH_DELAY="0", AI_RESTORE_RETRY_DELAY="0",
                        AI_RESTORE_INTERRUPT_TIMEOUT="0.35")
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)
        subprocess.run([*self.tmux, "-f", "/dev/null", "new-session", "-d", "-x", "80", "-y", "15",
                        "-c", str(self.cwd), "/bin/sh -i"], env=self.env, check=True)
        self.addCleanup(subprocess.run, [*self.tmux, "kill-server"], capture_output=True)
        self.target = subprocess.check_output(
            [*self.tmux, "display-message", "-p", "#{session_name}:#{window_index}.#{pane_index}"],
            text=True).strip()
        # The fixture ignores Ctrl-C like the native idle editor and logs any
        # input so the protected-session cases can detect an attempted interrupt.
        source = self.home / "agy.c"
        source.write_text(r"""
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
static void log_input(const char *text) {
    int fd = open(getenv("TEST_INPUTS"), O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd >= 0) { write(fd, text, strlen(text)); close(fd); }
}
static void interrupt(int sig) { log_input("interrupt\n"); }
int main(int argc, char **argv) {
    int status;
    signal(SIGINT, interrupt);
    if (fork() == 0) { execv(argv[1], argv + 1); _exit(127); }
    if (wait(&status) < 0 || status != 0) return 1;
    char line[256];
    while (fgets(line, sizeof(line), stdin)) {
        log_input(line);
        if (strcmp(line, "/exit\n") == 0) break;
    }
    return 0;
}
""")
        self.agy = self.home / "agy"
        subprocess.run(["cc", str(source), "-o", str(self.agy)], check=True, capture_output=True)
        self.command = shlex.join([str(self.agy), sys.executable, str(Path(__file__).resolve()), "--report",
                                   "--model", MODEL, "--mode", "auto", "--conversation", SID])
        self.plan = self.home / "plan"
        self.plan.write_text(json.dumps({
            "tool": "agy", "target": self.target, "kind": "resume", "restorable": True,
            "command": self.command, "cwd": str(self.cwd), "sid": SID, "agy_model": MODEL,
            "agy_mode": "auto", "agy_home": str(self.home / ".gemini/antigravity-cli"),
        }))
        (self.home / "dump").touch()
        self.wrong = {"model": {"id": "Gemini 4 Hydrogen (XHigh)"}, "cycle_mode": ""}

    def scenario(self, **values):
        (self.home / "scenario").write_text(json.dumps(values))

    def recover(self, attempts, *, pending=False):
        source = ["--retry-pending"] if pending else ["--plan", str(self.plan), "--dump", str(self.home / "dump")]
        return subprocess.run([str(ROOT / "bin/aipane-restore-executor"), *source, "--report-json"],
                              env={**self.env, "AI_RESTORE_MAX_ATTEMPTS": str(attempts)},
                              capture_output=True, text=True, timeout=25)

    def launches(self):
        return [json.loads(line) for line in (self.home / "launches").read_text().splitlines()]

    def assert_recovered(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["verified"], 1)
        launches = self.launches()
        self.assertEqual([entry[:4] for entry in launches], [[SID, MODEL, "auto", str(self.cwd)]] * 2)
        self.assertNotEqual(launches[0][4], launches[1][4])
        state = json.loads((self.home / "state/restore-pending.json").read_text())
        self.assertEqual(state["items"], [])
        self.assertEqual(state["history"][-1]["resolution"], "verified")

    def test_auto_retry_relaunches_exact_idle_session_with_missing_mode_and_wrong_model(self):
        self.scenario(status=self.wrong)
        self.assert_recovered(self.recover(2))

    def test_explicit_pending_retry_repairs_the_live_process_in_one_attempt(self):
        self.scenario(status=self.wrong, prompt=f"> \033[90m{HINT}\033[39m")
        self.assertEqual(self.recover(1).returncode, 1)
        self.assert_recovered(self.recover(1, pending=True))
        self.assertEqual(json.loads(self.recover(1, pending=True).stdout)["verified"], 0)
        self.assertEqual(len(self.launches()), 2)

    def test_recorded_default_agent_is_restored_after_a_custom_agent_was_loaded(self):
        item = json.loads(self.plan.read_text())
        self.plan.write_text(json.dumps({**item, "agy_agent": ""}))
        self.scenario(status={"agent": {"name": "reviewer"}})
        self.assert_recovered(self.recover(2))

    def test_legacy_missing_agent_does_not_reset_the_live_choice(self):
        preview = subprocess.check_output([str(ROOT / "bin/aipane-restore-executor"), "--plan", str(self.plan),
                                          "--dump", str(self.home / "dump"), "--plan-json"], env=self.env, text=True)
        item = json.loads(preview)
        self.assertNotIn("agy_agent", item)
        self.assertEqual(item["agy_effort"], "")
        self.assertEqual(item["agy_route"], "")
        self.scenario(status={"agent": {"name": "reviewer"}})
        self.assertEqual(self.recover(2).returncode, 0)
        self.assertEqual(len(self.launches()), 1)

    def test_agent_in_a_legacy_command_is_verified(self):
        item = json.loads(self.plan.read_text())
        self.plan.write_text(json.dumps({**item, "command": self.command + " --agent=reviewer"}))
        self.scenario(status={"agent": {"name": "other"}})
        self.assert_recovered(self.recover(2))

    def test_exact_settings_do_not_relaunch_even_with_busy_work(self):
        self.scenario(status={"agent_state": "working"})
        self.env["AIPANE_BIND_COMMAND"] = "/usr/bin/false"
        self.assertEqual(self.recover(1).returncode, 1)
        self.env["AIPANE_BIND_COMMAND"] = "/usr/bin/true"
        self.assertEqual(self.recover(1, pending=True).returncode, 0)
        self.assertEqual(len(self.launches()), 1)

    def assert_left_running(self, **values):
        self.scenario(**values)
        result = self.recover(2)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        before = self.launches()
        result = self.recover(2, pending=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(len(before), 1)
        self.assertEqual(self.launches(), before)
        self.assertFalse((self.home / "inputs").exists(), "executor sent input into the running agent")
        self.assertEqual(subprocess.check_output(
            [*self.tmux, "display-message", "-p", "-t", self.target, "#{pane_current_command}"],
            text=True).strip(), "agy")

    def start_existing(self, command):
        subprocess.run([*self.tmux, "send-keys", "-t", self.target, "-l", command], check=True)
        subprocess.run([*self.tmux, "send-keys", "-t", self.target, "Enter"], check=True)
        deadline = time.monotonic() + 3
        while not (self.home / "launches").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((self.home / "launches").exists())

    def test_direct_pane_process_without_enclosing_shell_is_left_running(self):
        self.scenario(status=self.wrong)
        self.start_existing("exec " + self.command)
        self.assertEqual(self.recover(1).returncode, 1)
        result = self.recover(1, pending=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(subprocess.check_output(
            [*self.tmux, "display-message", "-p", "-t", self.target, "#{pane_current_command}"],
            text=True).strip(), "agy")
        self.assertEqual(len(self.launches()), 1)

    def test_snapshot_only_verifies_existing_session_until_an_explicit_retry(self):
        self.scenario(status=self.wrong)
        self.start_existing(self.command)
        self.assertEqual(self.recover(2).returncode, 1)
        self.assertEqual(len(self.launches()), 1)
        self.assert_recovered(self.recover(1, pending=True))

    def test_wrong_foreground_conversation_is_left_running(self):
        self.assert_left_running(status={**self.wrong, "conversation_id": OTHER})

    def test_busy_session_is_left_running(self):
        self.assert_left_running(status={**self.wrong, "agent_state": "working"})

    def test_idle_background_job_is_left_running(self):
        self.assert_left_running(status={**self.wrong, "task_count": 1})

    def test_wrong_workspace_is_left_running(self):
        self.assert_left_running(status={**self.wrong, "cwd": str(self.home)})

    def test_foreign_store_is_left_running(self):
        self.assert_left_running(status=self.wrong, record={"agy_home": str(self.home / "other store")})

    def test_typed_draft_and_its_cursor_at_home_are_left_running(self):
        self.assert_left_running(status=self.wrong, prompt="> please keep my draft")

    def test_multiline_draft_at_first_column_is_left_running(self):
        self.assert_left_running(status=self.wrong, prompt=">\r\n" + "─" * 80 + "\r\nkeep this second line")

    def test_draft_repeating_the_hint_is_left_running(self):
        self.assert_left_running(status=self.wrong, prompt=f"> {HINT}")

    def intercept_prompt_capture(self, code):
        wrapper = self.home / "intercept.py"
        wrapper.write_text(
            "import subprocess, sys, time\nfrom pathlib import Path\n"
            f"tmux = {self.tmux!r}\ntarget = {self.target!r}\n"
            "args = sys.argv[1:]\n"
            "result = subprocess.run(tmux + args, capture_output=True)\n"
            "if 'capture-pane' in args and 'display-message' in args:\n"
            "    off = subprocess.check_output(tmux + ['display-message', '-p', '-t', target, '#{pane_input_off}']).strip()\n"
            + textwrap.indent(textwrap.dedent(code), "    ")
            + "sys.stdout.buffer.write(result.stdout)\nsys.stderr.buffer.write(result.stderr)\nsys.exit(result.returncode)\n"
        )
        self.env["AIPANE_TMUX"] = shlex.join([sys.executable, str(wrapper)])

    def test_input_arriving_after_first_prompt_check_stays_in_the_editor(self):
        self.scenario(status=self.wrong)
        self.assertEqual(self.recover(1).returncode, 1)
        draft = "touch " + shlex.quote(str(self.home / "executed")) + " #"
        self.intercept_prompt_capture(f"""
            if off == b'0':
                subprocess.run(tmux + ['send-keys', '-l', '-t', target, {draft!r}], check=True)
                for _ in range(50):
                    if b'touch ' in subprocess.check_output(tmux + ['capture-pane', '-p', '-t', target]): break
                    time.sleep(.01)
        """)
        result = self.recover(1, pending=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(len(self.launches()), 1)
        self.assertFalse((self.home / "executed").exists())
        self.assertEqual(subprocess.check_output(
            [*self.tmux, "display-message", "-p", "-t", self.target, "#{pane_current_command} #{pane_input_off}"],
            text=True).strip(), "agy 0")
        self.assertIn("touch ", subprocess.check_output([*self.tmux, "capture-pane", "-p", "-t", self.target], text=True))

    def test_executor_death_releases_held_input(self):
        self.scenario(status=self.wrong)
        self.assertEqual(self.recover(1).returncode, 1)
        held, release = self.home / "held", self.home / "release"
        self.intercept_prompt_capture(f"""
            if off == b'1':
                Path({str(held)!r}).touch()
                for _ in range(300):
                    if Path({str(release)!r}).exists(): break
                    time.sleep(.01)
        """)
        def pane_state():
            return subprocess.check_output([*self.tmux, "display-message", "-p", "-t", self.target,
                                            "#{pane_current_command}/#{pane_input_off}/#{@aipane-recovery-input-owner}"],
                                           text=True).strip()

        with subprocess.Popen([str(ROOT / "bin/aipane-restore-executor"), "--retry-pending"],
                              env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as executor:
            try:
                deadline = time.monotonic() + 5
                while not held.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(held.exists(), "executor never obtained the lock")
                self.assertTrue(pane_state().startswith("agy/1/"))
                subprocess.run([*self.tmux, "send-keys", "-t", self.target, "-l", "blocked-text"], check=True)
            finally:
                executor.kill()
                executor.wait()
                release.touch()
        deadline = time.monotonic() + 2
        while pane_state() != "agy/0/" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(pane_state(), "agy/0/")
        self.assertNotIn("blocked-text", subprocess.check_output([*self.tmux, "capture-pane", "-p", "-t", self.target], text=True))

    def test_previously_disabled_input_stays_disabled(self):
        self.scenario(status=self.wrong)
        self.assertEqual(self.recover(1).returncode, 1)
        subprocess.run([*self.tmux, "select-pane", "-d", "-t", self.target], check=True)
        self.assertEqual(self.recover(1, pending=True).returncode, 1)
        self.assertEqual(subprocess.check_output(
            [*self.tmux, "display-message", "-p", "-t", self.target, "#{pane_current_command} #{pane_input_off}"],
            text=True).strip(), "agy 1")

    def test_tmux_copy_mode_is_left_running(self):
        self.scenario(status=self.wrong)
        self.assertEqual(self.recover(1).returncode, 1)
        subprocess.run([*self.tmux, "copy-mode", "-t", self.target], check=True)
        self.assertEqual(self.recover(1, pending=True).returncode, 1)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(subprocess.check_output(
            [*self.tmux, "display-message", "-p", "-t", self.target, "#{pane_in_mode}"],
            text=True).strip(), "1")

    def test_slash_menu_is_left_running(self):
        self.assert_left_running(status=self.wrong, modal=True)

    def test_pending_retry_recovers_pane_with_single_row_swarm_bar(self):
        # Verbatim Solarized Dark Swarm bar from agy 1.6.1 (1:12.1).
        swarm_bar = (
            "\x1b[39m  \x1b[38;2;181;137;0m●\x1b[39m Swarm(Polish bi…)  "
            "\x1b[38;2;147;161;161mlive-verifier: …\x1b[38;2;131;148;150m · 9 posts · "
            "\x1b[38;2;38;139;210malt+s\x1b[38;2;131;148;150m board · "
            "\x1b[38;2;38;139;210malt+x\x1b[38;2;131;148;150m dismiss"
        )
        self.scenario(
            status=self.wrong,
            border_prefix="\x1b[38;2;7;54;66m",
            prompt="\x1b[38;2;38;139;210m>\x1b[39m",
            swarm_bar=swarm_bar,
        )
        self.assertEqual(self.recover(1).returncode, 1)
        self.assert_recovered(self.recover(1, pending=True))

    def test_pending_retry_refuses_short_helium_banner_pane_with_clear_diagnostic(self):
        subprocess.run([*self.tmux, "resize-window", "-x", "39", "-y", "7"], check=True)
        banner = "\r\n".join([
            "     \x1b[38;2;88;110;117minstead.\x1b[39m",
            "",
            "",
            " \x1b[38;2;181;137;0m┃\x1b[39m \x1b[1mIntroducing Gemini Helium\x1b[0m",
            " \x1b[38;2;181;137;0m┃\x1b[39m The next evolution of Gemini",
            " \x1b[38;2;181;137;0m┃\x1b[39m models for efficient, fast tasks.",
            " \x1b[38;2;181;137;0m┃\x1b[39m \x1b[38;2;101;123;131mesc to dismiss\x1b[39m",
        ])
        self.assert_left_running(
            status=self.wrong,
            raw_screen=banner,
            hide_cursor=True,
            cursor_pos="7;18",
        )
        state = json.loads((self.home / "state/restore-pending.json").read_text())
        self.assertIn("Antigravity input prompt is not visible", state["items"][0]["last_error"])
        self.assertIn("39x7", state["items"][0]["last_error"])


class AgyPromptCheckTests(unittest.TestCase):
    """Deterministic unit tests for Tmux.agy_prompt_check using verbatim agy 1.6.1 ANSI fixtures."""

    def _run_check(
        self,
        *,
        rows: list[str],
        width: int,
        y: int,
        cursor_flag: int = 1,
        cursor_x: int = 2,
        cmd: str = "agy",
        in_mode: int = 0,
        sync: int = 0,
        input_off: int = 0,
        shell_pid: str = "91824",
    ) -> tuple[str, str]:
        from recovery import Tmux

        tmux = Tmux(dict(os.environ))
        header = f"{cmd} {in_mode} {cursor_flag} {cursor_x} {y} {width} {shell_pid} {sync} {input_off}"
        stdout = "\n".join([header, *rows]) + "\n"
        tmux.run = lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout, "")
        return tmux.agy_prompt_check("%1", input_off=bool(input_off))

    def test_accepts_verbatim_light_and_dark_swarm_bar_captures_and_best_of_n_hint(self):
        light_border = "\x1b[38;2;238;232;213m"
        dark_border = "\x1b[38;2;7;54;66m"
        cases = (
            (
                "0:8.1-light-done-with-auto-hint",
                158,
                light_border,
                "\x1b[38;2;38;139;210m>\x1b[39m \x1b[38;2;101;123;131mAuto mode: edits & safe commands auto-approved (shift+tab to cycle)\x1b[39m",
                "\x1b[39m  \x1b[38;2;133;153;0m●\x1b[39m Swarm(赵翔宇深挖与薪资xQc推断)  \x1b[38;2;88;110;117mDone\x1b[38;2;101;123;131m · 72 posts · \x1b[38;2;38;139;210malt+s\x1b[38;2;101;123;131m board · \x1b[38;2;38;139;210malt+x\x1b[38;2;101;123;131m dismiss\x1b[39m",
            ),
            (
                "0:8.1-dark-bare-prompt",
                158,
                dark_border,
                "\x1b[38;2;38;139;210m>\x1b[39m",
                "\x1b[39m  \x1b[38;2;133;153;0m●\x1b[39m Swarm(赵翔宇深挖与薪资xQc推断)  \x1b[38;2;147;161;161mDone\x1b[38;2;131;148;150m · 72 posts · \x1b[38;2;38;139;210malt+s\x1b[38;2;131;148;150m board · \x1b[38;2;38;139;210malt+x\x1b[38;2;131;148;150m dismiss\x1b[39m",
            ),
            (
                "1:12.1-dark-amber-no-trailing-reset",
                79,
                dark_border,
                "\x1b[38;2;38;139;210m>\x1b[39m",
                "\x1b[39m  \x1b[38;2;181;137;0m●\x1b[39m Swarm(Polish bi…)  \x1b[38;2;147;161;161mlive-verifier: …\x1b[38;2;131;148;150m · 9 posts · \x1b[38;2;38;139;210malt+s\x1b[38;2;131;148;150m board · \x1b[38;2;38;139;210malt+x\x1b[38;2;131;148;150m dismiss",
            ),
            (
                "1:13.2-light-cjk-preview",
                158,
                light_border,
                "\x1b[38;2;38;139;210m>\x1b[39m",
                "\x1b[39m  \x1b[38;2;181;137;0m●\x1b[39m Swarm(理清李名弈角色与立场)  \x1b[38;2;88;110;117mwechat-scout: @coordinator [done] 【切片 1：本机微信全量线索】只读调查完成。 ### 1. …\x1b[38;2;101;123;131m · 8 posts · \x1b[38;2;38;139;210malt+s\x1b[38;2;101;123;131m board · \x1b[38;2;38;139;210malt+x\x1b[38;2;101;123;131m dismiss",
            ),
            (
                "1:22.1-dark-amber-75w",
                75,
                dark_border,
                "\x1b[38;2;38;139;210m>\x1b[39m",
                "\x1b[39m  \x1b[38;2;181;137;0m●\x1b[39m Swarm(Reorg…)  \x1b[38;2;147;161;161mvault-archive: …\x1b[38;2;131;148;150m · 6 posts · \x1b[38;2;38;139;210malt+s\x1b[38;2;131;148;150m board · \x1b[38;2;38;139;210malt+x\x1b[38;2;131;148;150m dismiss",
            ),
            (
                "untitled-1-post-best-of-n-hint",
                80,
                dark_border,
                "\x1b[38;2;38;139;210m>\x1b[39m \x1b[38;2;101;123;131mBest-of-N mode: parallel arms, /model to pick models (shift+tab to cycle)\x1b[39m",
                "\x1b[39m  \x1b[38;2;133;153;0m●\x1b[39m Swarm()  \x1b[38;2;147;161;161mDone\x1b[38;2;131;148;150m · 1 post · \x1b[38;2;38;139;210malt+s\x1b[38;2;131;148;150m board",
            ),
            (
                "narrow-truncated-swarm-title",
                26,
                dark_border,
                "\x1b[38;2;38;139;210m>\x1b[39m",
                "\x1b[39m  \x1b[38;2;181;137;0m●\x1b[39m Swarm(Long task title…",
            ),
        )
        for name, width, bprefix, prompt, swarm_bar in cases:
            with self.subTest(case=name):
                border = bprefix + ("─" * width)
                rows = [
                    " ┃ esc to dismiss",
                    border,
                    prompt,
                    border,
                    swarm_bar,
                    border,
                    "status line 1",
                    "status line 2",
                ]
                pid, err = self._run_check(rows=rows, width=width, y=2)
                self.assertEqual((pid, err), ("91824", ""))

    def test_rejects_spoofed_swarm_bar_active_workers_and_quoted_history(self):
        width = 80
        dark_border = "\x1b[38;2;7;54;66m" + ("─" * width)
        plain_border = "─" * width
        native_swarm = (
            "\x1b[39m  \x1b[38;2;133;153;0m●\x1b[39m Swarm(Task)  "
            "\x1b[38;2;147;161;161mDone\x1b[38;2;131;148;150m · 3 posts · "
            "\x1b[38;2;38;139;210malt+s\x1b[38;2;131;148;150m board · "
            "\x1b[38;2;38;139;210malt+x\x1b[38;2;131;148;150m dismiss\x1b[39m"
        )
        plain_swarm = "  ● Swarm(Task)  Done · 3 posts · alt+s board · alt+x dismiss"
        prompt = "\x1b[38;2;38;139;210m>\x1b[39m"

        # 1. Pasted multiline draft with plain border + plain Swarm bar inside colored editor.
        pid, err = self._run_check(
            rows=["", dark_border, prompt, plain_border, plain_swarm, dark_border, "status"],
            width=width, y=2,
        )
        self.assertEqual((pid, err), ("", "could not confirm an empty Antigravity input prompt"))

        # 2. Uncolored fixture borders + plain pasted Swarm bar (no native SGR around ●).
        pid, err = self._run_check(
            rows=["", plain_border, ">", plain_border, plain_swarm, plain_border, "status"],
            width=width, y=2,
        )
        self.assertEqual((pid, err), ("", "could not confirm an empty Antigravity input prompt"))

        # 3. Multi-row active Swarm (running worker row below Swarm bar before closing border).
        pid, err = self._run_check(
            rows=[
                "", dark_border, prompt, dark_border, native_swarm,
                "  \x1b[38;2;38;139;210m⠋\x1b[39m worker-1  running tool",
                dark_border, "status",
            ],
            width=width, y=2,
        )
        self.assertEqual((pid, err), ("", "could not confirm an empty Antigravity input prompt"))

        # 4. Quoted prompt + colored Swarm bar scrolled up in history (real prompt borders below y+3).
        pid, err = self._run_check(
            rows=[
                "", dark_border, prompt, dark_border, native_swarm, dark_border,
                "assistant output", dark_border, prompt, dark_border, "status",
            ],
            width=width, y=2,
        )
        self.assertEqual((pid, err), ("", "could not confirm an empty Antigravity input prompt"))

    def test_rejects_short_helium_banner_captures_with_invisible_prompt_diagnostic(self):
        # Verbatim 0:1.4 (25x7) and 1:11.6 (39x7) captures from agy 1.6.1.
        pane_0_1_4 = [
            "     \x1b[38;2;88;110;117m(XHigh)\" instead.\x1b[39m",
            "",
            "",
            " \x1b[38;2;181;137;0m┃\x1b[39m \x1b[1mIntroducing Gemini\x1b[0m",
            " \x1b[38;2;181;137;0m┃\x1b[39m \x1b[1mHelium\x1b[0m",
            " \x1b[38;2;181;137;0m┃\x1b[39m The next evolution",
            " \x1b[38;2;181;137;0m┃\x1b[39m of Gemini models for",
        ]
        pid, err = self._run_check(rows=pane_0_1_4, width=25, y=6, cursor_flag=0, cursor_x=23)
        self.assertEqual(pid, "")
        self.assertIn("Antigravity input prompt is not visible", err)
        self.assertIn("25x7", err)

        pane_1_11_6 = [
            "     \x1b[38;2;88;110;117minstead.\x1b[39m",
            "",
            "",
            " \x1b[38;2;181;137;0m┃\x1b[39m \x1b[1mIntroducing Gemini Helium\x1b[0m",
            " \x1b[38;2;181;137;0m┃\x1b[39m The next evolution of Gemini",
            " \x1b[38;2;181;137;0m┃\x1b[39m models for efficient, fast tasks.",
            " \x1b[38;2;181;137;0m┃\x1b[39m \x1b[38;2;101;123;131mesc to dismiss\x1b[39m",
        ]
        pid, err = self._run_check(rows=pane_1_11_6, width=39, y=6, cursor_flag=0, cursor_x=17)
        self.assertEqual(pid, "")
        self.assertIn("Antigravity input prompt is not visible", err)
        self.assertIn("39x7", err)


class AgyShellRegainControlTests(unittest.TestCase):
    """Deterministic unit tests for shell foreground regain and submit races after SIGTERM."""

    def _make_executor(self, *, interrupt_timeout: float = 0.2, poll_interval: float = 0.01):
        from recovery import RestoreExecutor

        env = {
            **os.environ,
            "AI_RESTORE_INTERRUPT_TIMEOUT": str(interrupt_timeout),
            "AI_RESTORE_POLL_INTERVAL": str(poll_interval),
            "AI_RESTORE_VERIFY_TIMEOUT": "1",
            "AI_RESTORE_VERIFY_STABILITY": "0.1",
        }
        executor = RestoreExecutor(env)
        item = {
            "target": "s:1.1",
            "pane_id": "%9",
            "server_pid": "2788",
            "socket_path": "/tmp/tmux-test",
            "tool": "agy",
            "kind": "resume",
            "restorable": True,
            "cwd": "/tmp",
            "sid": SID,
            "command": f"AIPANE_AUTO_RESUME=1 aipane-agy-launch --conversation {SID}",
            "agy_home": "/tmp/agy-home",
            "agy_model": "Gemini 4 Neon (XHigh)",
            "agy_effort": "xhigh",
            "agy_mode": "auto",
            "agy_agent": "",
            "agy_route": "plan",
        }
        current = {
            "pid": 9001,
            "started_at": 1234.0,
            "generation": 1,
            "tty": "ttys009",
            "state": "idle",
            "cwd": "/tmp",
            "session_id": SID,
            "agy_home": "/tmp/agy-home",
            "model": {"id": "Gemini Helium (XHigh)", "effort": "xhigh"},
            "cycle_mode": "auto",
            "agent_name": "",
            "route": "plan",
        }
        return executor, item, current

    def _run_recover(self, executor, item, current, process_responses, *, submit_return=True):
        import agy_sessions

        @contextmanager
        def fake_hold(_item, _shell_pid):
            yield "owner-token"

        calls: list[int] = []
        killed: list[tuple[int, int]] = []
        submitted: list[tuple] = []

        def fake_process_info(pid: int):
            calls.append(pid)
            idx = min(len(calls) - 1, len(process_responses) - 1)
            return process_responses[idx]

        def fake_submit(it, spid, owner, cmd, **kwargs):
            submitted.append((it, spid, owner, cmd, kwargs))
            return submit_return

        writers_iter = iter([set(), set()])

        with patch.object(executor, "agy_session", return_value=current), \
             patch.object(executor, "agy_config_matches", return_value=False), \
             patch.object(executor, "agy_idle_for_retry", return_value=True), \
             patch.object(executor.tmux, "agy_prompt_check", return_value=("500", "")), \
             patch.object(executor.tmux, "hold_agy_input", side_effect=fake_hold), \
             patch.object(executor.tmux, "agy_prompt_shell_pid", return_value="500"), \
             patch.object(executor, "wait_for_shell", return_value=True), \
             patch.object(executor.tmux, "submit_after_agy_exit", side_effect=fake_submit), \
             patch.object(agy_sessions, "session_writers", side_effect=lambda *a, **kw: next(writers_iter, set())), \
             patch.object(agy_sessions, "process_info", side_effect=fake_process_info), \
             patch("recovery.os.kill", side_effect=lambda pid, sig: killed.append((pid, sig))):
            attempt, error = executor.recover_running_agy(item, retry=True)
        return attempt, error, calls, killed, submitted

    def test_delayed_model_catalog_keeps_live_conversation_for_verification(self):
        executor, item, current = self._make_executor()
        warning = "model gemini-4-neon-xhigh is not recognized as a known model or custom\nmodel in settings. Ignoring the flag."
        with patch.object(executor.tmux, "capture_visible", return_value=warning):
            attempt, error, _, killed, submitted = self._run_recover(executor, item, current, [None])
        self.assertEqual(error, "")
        self.assertTrue(attempt.existing_process)
        self.assertEqual((killed, submitted), ([], []))

    def test_recover_running_agy_polls_transient_shell_foreground_race_and_submits(self):
        executor, item, current = self._make_executor(interrupt_timeout=0.5, poll_interval=0.005)
        shell_bg = {"pid": 500, "ppid": 1, "started_at": 1000.0, "tty": "ttys009", "foreground": False, "executable": "zsh"}
        shell_fg = {**shell_bg, "foreground": True}
        # Initial check (bg) + 2 transient post-SIGTERM polls (bg) + foreground regained (fg).
        attempt, error, calls, killed, submitted = self._run_recover(
            executor, item, current, [shell_bg, shell_bg, shell_bg, shell_fg],
        )
        self.assertEqual(error, "")
        self.assertIsNotNone(attempt)
        self.assertTrue(attempt.sent)
        self.assertEqual(killed, [(9001, signal.SIGTERM)])
        self.assertEqual(calls, [500, 500, 500, 500])
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0][1:3], ("500", "owner-token"))
        self.assertEqual(submitted[0][4], {"timeout": executor.interrupt_timeout, "poll_interval": executor.poll_interval})

    def test_recover_running_agy_fails_after_deadline_when_shell_stays_background(self):
        executor, item, current = self._make_executor(interrupt_timeout=0.04, poll_interval=0.005)
        shell_bg = {"pid": 500, "ppid": 1, "started_at": 1000.0, "tty": "ttys009", "foreground": False, "executable": "zsh"}
        attempt, error, calls, killed, submitted = self._run_recover(
            executor, item, current, [shell_bg],
        )
        self.assertIsNone(attempt)
        self.assertEqual(error, "original shell did not regain control of the pane")
        self.assertEqual(killed, [(9001, signal.SIGTERM)])
        self.assertGreaterEqual(len(calls), 3)
        self.assertEqual(submitted, [])

    def test_recover_running_agy_fails_fast_when_shell_exits_or_identity_changes(self):
        shell_bg = {"pid": 500, "ppid": 1, "started_at": 1000.0, "tty": "ttys009", "foreground": False, "executable": "zsh"}
        cases = (
            ("exited", None),
            ("started_at_changed", {**shell_bg, "started_at": 2000.0, "foreground": True}),
            ("tty_changed", {**shell_bg, "tty": "ttys010", "foreground": True}),
            ("executable_changed", {**shell_bg, "executable": "bash", "foreground": True}),
        )
        for label, post_exit in cases:
            with self.subTest(case=label):
                executor, item, current = self._make_executor(interrupt_timeout=5.0, poll_interval=0.05)
                start = time.monotonic()
                attempt, error, calls, killed, submitted = self._run_recover(
                    executor, item, current, [shell_bg, post_exit],
                )
                elapsed = time.monotonic() - start
                self.assertIsNone(attempt)
                self.assertEqual(error, "original shell did not regain control of the pane")
                self.assertEqual(killed, [(9001, signal.SIGTERM)])
                self.assertEqual(calls, [500, 500])
                self.assertLess(elapsed, 0.5, f"{label} should fail fast, not wait out interrupt_timeout")
                self.assertEqual(submitted, [])

    def test_submit_after_agy_exit_tolerates_transient_precmd_and_fails_fast_on_lock_drift(self):
        from recovery import FIELD_SEPARATOR, Tmux

        item = {"pane_id": "%9", "server_pid": "2788"}

        def lock_stdout(cmd_name: str, *, in_mode: str = "0", input_off: str = "1", owner: str = "tok", shell_pid: str = "500") -> str:
            return FIELD_SEPARATOR.join(("2788", "%9", shell_pid, in_mode, "0", input_off, owner, cmd_name)) + "\n"

        # 1. Transient precmd helpers before clear and after clear both settle cleanly.
        tmux = Tmux(dict(os.environ))
        responses = iter([
            subprocess.CompletedProcess((), 0, lock_stdout("starship"), ""),
            subprocess.CompletedProcess((), 0, lock_stdout("git"), ""),
            subprocess.CompletedProcess((), 0, lock_stdout("zsh"), ""),
            subprocess.CompletedProcess((), 0, "", ""),          # clear succeeds
            subprocess.CompletedProcess((), 0, "changed\n", ""), # finished sees brief precmd flicker
            subprocess.CompletedProcess((), 0, lock_stdout("tput"), ""),
            subprocess.CompletedProcess((), 0, lock_stdout("zsh"), ""),
            subprocess.CompletedProcess((), 0, "", ""),          # finished succeeds
        ])
        seen_cmds: list[tuple[str, ...]] = []

        def fake_run(*args, **_kw):
            seen_cmds.append(args)
            return next(responses)

        tmux.run = fake_run
        ok = tmux.submit_after_agy_exit(item, "500", "tok", "echo hi", timeout=0.5, poll_interval=0.005)
        self.assertTrue(ok)
        if_shells = [args for args in seen_cmds if args[0] == "if-shell"]
        self.assertEqual(len(if_shells), 3)  # 1 clear + 1 changed finished + 1 succeeded finished

        # 2. Lock drift before clear fails immediately without sleeping or sending keys.
        for label, bad_out in (
            ("copy_mode", lock_stdout("zsh", in_mode="1")),
            ("input_enabled", lock_stdout("zsh", input_off="0")),
            ("owner_changed", lock_stdout("zsh", owner="other")),
            ("shell_pid_changed", lock_stdout("zsh", shell_pid="999")),
        ):
            with self.subTest(drift_before_clear=label):
                tmux = Tmux(dict(os.environ))
                calls: list[tuple[str, ...]] = []
                tmux.run = lambda *a, _o=bad_out, _c=calls, **_kw: (_c.append(a) or subprocess.CompletedProcess(a, 0, _o, ""))
                start = time.monotonic()
                self.assertFalse(tmux.submit_after_agy_exit(item, "500", "tok", "echo hi", timeout=5.0, poll_interval=0.05))
                self.assertLess(time.monotonic() - start, 0.5)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0], "display-message")

        # 3. Lock drift right after clear fails fast without retrying finished.
        tmux = Tmux(dict(os.environ))
        post_clear_responses = iter([
            subprocess.CompletedProcess((), 0, lock_stdout("zsh"), ""),
            subprocess.CompletedProcess((), 0, "", ""),          # clear succeeds
            subprocess.CompletedProcess((), 0, "changed\n", ""), # finished sees copy-mode
            subprocess.CompletedProcess((), 0, lock_stdout("zsh", in_mode="1"), ""),
        ])
        post_calls: list[tuple[str, ...]] = []

        def fake_post_run(*args, **_kw):
            post_calls.append(args)
            return next(post_clear_responses)

        tmux.run = fake_post_run
        start = time.monotonic()
        self.assertFalse(tmux.submit_after_agy_exit(item, "500", "tok", "echo hi", timeout=5.0, poll_interval=0.05))
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(len(post_calls), 4)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--report"]:
        report_fixture()
    else:
        unittest.main()

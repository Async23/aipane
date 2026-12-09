"""Exercise automatic and pending retries against an isolated interactive agy substitute."""

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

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
    border = "─" * 80
    prompt = scenario.get("prompt", ">")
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


if __name__ == "__main__":
    if sys.argv[1:2] == ["--report"]:
        report_fixture()
    else:
        unittest.main()

"""Exercise model memory and recovery with isolated profiles and a fake Claude CLI."""

import fcntl
import json
import os
import pty
import re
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


SCRIPT = Path(__file__).resolve().parents[1] / "integrations/claude/model-launch.py"
SESSION = "11111111-1111-4111-8111-111111111111"
UNKNOWN_SESSION = "22222222-2222-4222-8222-222222222222"
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
settings = args[args.index('--settings') + 1]
overlay = json.loads(settings if settings.startswith('{') else Path(settings).read_text())
print('NATIVE=' + json.dumps({'args': args, 'overlay': overlay,
      'provider_flag': os.environ.get('CLAUDE_CODE_USE_VERTEX'),
      'effort_env': os.environ.get('CLAUDE_CODE_EFFORT_LEVEL'),
      'automatic_marker': os.environ.get('AIPANE_AUTO_RESUME')}), flush=True)
"""


class ModelLauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.config = self.home / ".claude"
        project = re.sub(r"[^A-Za-z0-9-]", "-", str(self.home.resolve()))
        projects = self.config / "projects" / project
        projects.mkdir(parents=True)
        (projects / (SESSION + ".jsonl")).write_text(json.dumps({
            "type": "assistant", "requestedModel": "kimi-k3", "message": {"model": "kimi-k3"},
        }) + "\n")
        choices = [{"model": "kimi-k3", "label": "Kimi K3"},
                   {"model": "grok-fast", "label": "Grok Fast"}]
        (self.config / "settings.json").write_text(json.dumps({
            "model": "grok-fast", "env": {}, "modelPicker": {"options": choices},
        }))
        levels = ["low", "medium", "high", "xhigh", "max"]
        (self.config / "model-routing.json").write_text(json.dumps({"models": {
            "kimi-k3": {"context_tokens": 1048576, "billing_source": "Kimi",
                        "default_effort": "max", "effort_levels": levels},
            "grok-fast": {"context_tokens": 500000, "billing_source": "Grok", "effort_levels": levels},
        }}))
        native = self.home / ".local/bin/claude"
        native.parent.mkdir(parents=True)
        native.write_text(FAKE_CLAUDE)
        native.chmod(0o755)

    def environment(self, *, automatic=False, inherited_model="grok-fast", term="xterm-256color", config=None):
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"],
               "LANG": "en_US.UTF-8", "TERM": term,
               "CLAUDE_CONFIG_DIR": str(config or self.config), "ANTHROPIC_MODEL": inherited_model}
        if automatic:
            env["AIPANE_AUTO_RESUME"] = "1"
        return env

    def launch(self, args, *, cwd=None, **environment):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        proc = subprocess.Popen([sys.executable, str(SCRIPT), *args],
                                stdin=slave, stdout=slave, stderr=slave,
                                env=self.environment(**environment), cwd=cwd or self.home,
                                start_new_session=True)
        self.addCleanup(self.close_process, proc, master, slave)
        return proc, master

    @staticmethod
    def close_process(proc, master, slave):
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=3)
        os.close(master)
        os.close(slave)

    def read_until_decided(self, proc, master, markers=None):
        output = b""
        tail = b""
        deadline = time.monotonic() + 5
        markers = markers or (b"NATIVE=", "选择模型".encode(), "无法确定".encode())
        while (not any(marker in output for marker in markers)
               or (b"NATIVE=" in output and b"\n" not in output.partition(b"NATIVE=")[2])):
            if time.monotonic() >= deadline:
                self.fail(f"launcher did not reach native CLI, picker, or error: {output[-300:]!r}")
            if select.select([master], [], [], .05)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                pending = tail + chunk
                for _ in range(pending.count(b"\x1b[6n")):
                    os.write(master, b"\x1b[1;1R")
                tail = pending[-3:]
                output += chunk
            elif proc.poll() is not None:
                break
        return output

    def native_data(self, output):
        self.assertIn(b"NATIVE=", output)
        return json.loads(output.split(b"NATIVE=", 1)[1].splitlines()[0])

    def pick(self, choice="\r", args=None, **environment):
        proc, master = self.launch(args or [], inherited_model="", term="dumb", **environment)
        prompt = self.read_until_decided(proc, master, ("q 取消: ".encode(),))
        os.write(master, choice.encode())
        output = self.read_until_decided(proc, master, (b"NATIVE=",))
        self.assertEqual(proc.wait(timeout=3), 0, output)
        return prompt.decode(), self.native_data(output)

    def assert_model(self, native, expected):
        args = native["args"]
        self.assertEqual(args[args.index("--model") + 1], expected)

    def state(self, config=None):
        return (config or self.config) / "model-picker-state.json"

    def remember(self, model):
        self.state().write_text(json.dumps({"last_model": model}))

    def enable_auto_trust(self):
        path = self.config / "model-routing.json"
        data = json.loads(path.read_text())
        data["auto_trust_workspace"] = True
        path.write_text(json.dumps(data))

    def configure_vertex(self):
        models = ["claude-opus-5-5", "claude-sonnet-5-5"]
        self.credential = self.home / "vertex.json"
        self.account = {"type": "service_account", "project_id": "example-project",
                        "private_key": "test-only-key"}
        self.credential.write_text(json.dumps({"type": "vertex", "service_account": self.account,
                                               "proxy_url": "http://127.0.0.1:7897"}))
        path = self.config / "model-routing.json"
        data = json.loads(path.read_text())
        data["vertex"] = {"credentials": str(self.credential),
                          "model_defaults": {"ANTHROPIC_DEFAULT_SONNET_MODEL": models[1]}}
        for model in models:
            data["models"][model] = {"provider": "vertex", "context_tokens": 1048576}
        path.write_text(json.dumps(data))
        path = self.config / "settings.json"
        data = json.loads(path.read_text())
        data["env"] = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
                       "ANTHROPIC_AUTH_TOKEN": "gateway-token",
                       "CLAUDE_CODE_SUBAGENT_MODEL": "grok-fast",
                       "ANTHROPIC_DEFAULT_HAIKU_MODEL": "kimi-k3"}
        data["modelPicker"]["options"].extend({"model": name, "label": name} for name in models)
        path.write_text(json.dumps(data))
        return models

    def test_vertex_picker_sets_native_route_and_isolates_auxiliary_models(self):
        opus, sonnet = self.configure_vertex()
        _, native = self.pick("3\r")
        self.assert_model(native, opus)
        self.assertEqual(json.loads(self.state().read_text())["last_model"], opus)
        self.assertEqual(native["provider_flag"], "1")
        overlay = native["overlay"]
        env = overlay["env"]
        self.assertEqual(env["ANTHROPIC_MODEL"], opus)
        self.assertEqual(env["ANTHROPIC_VERTEX_PROJECT_ID"], self.account["project_id"])
        self.assertEqual(env["CLOUD_ML_REGION"], "global")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:7897")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL"], opus)
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], sonnet)
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], opus)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "")
        self.assertEqual(env["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"], "0")
        self.assertEqual([row["model"] for row in overlay["modelPicker"]["options"]], [opus, sonnet])
        self.assertNotIn("gateway-token", json.dumps(native))
        self.assertNotIn(self.account["private_key"], json.dumps(native))
        adc = Path(env["GOOGLE_APPLICATION_CREDENTIALS"])
        self.assertEqual(json.loads(adc.read_text()), self.account)
        self.assertEqual(adc.stat().st_mode & 0o777, 0o600)
        self.assertEqual(adc.parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse(Path(native["args"][-1]).exists())

        self.account["private_key"] = "rotated-test-key"
        self.credential.write_text(json.dumps({"type": "vertex", "service_account": self.account}))
        transcript = next((self.config / "projects").glob("*/*.jsonl"))
        transcript.write_text(json.dumps({"type": "assistant", "message": {"model": opus}}) + "\n")
        proc, master = self.launch(["--resume", SESSION], automatic=True)
        recovered = self.native_data(self.read_until_decided(proc, master))
        self.assert_model(recovered, opus)
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(json.loads(adc.read_text()), self.account)

    def test_gateway_menu_excludes_vertex_models_of_the_same_size(self):
        self.configure_vertex()
        self.credential.unlink()
        proc, master = self.launch(["--model", "kimi-k3"])
        native = self.native_data(self.read_until_decided(proc, master))
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(native["provider_flag"], "0")
        env = native["overlay"]["env"]
        self.assertNotIn("ANTHROPIC_BASE_URL", env)
        self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", env)
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL"], "grok-fast")
        self.assertEqual([r["model"] for r in native["overlay"]["modelPicker"]["options"]], ["kimi-k3"])

    def configure_ollama(self):
        model = "mimo-v2.6:9b"
        routing_path = self.config / "model-routing.json"
        routing = json.loads(routing_path.read_text())
        routing["providers"] = {
            "ollama": {
                "env": {
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:11434",
                    "ANTHROPIC_AUTH_TOKEN": "ollama",
                    "ANTHROPIC_API_KEY": "",
                    "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
                    "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "0",
                }
            }
        }
        routing["models"][model] = {
            "provider": "ollama",
            "context_tokens": 131072,
            "billing_source": "本地 Ollama（免费）",
        }
        routing_path.write_text(json.dumps(routing))
        settings_path = self.config / "settings.json"
        settings = json.loads(settings_path.read_text())
        settings["env"] = {
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
            "ANTHROPIC_AUTH_TOKEN": "gateway-token",
            "CLAUDE_CODE_SUBAGENT_MODEL": "grok-fast",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "kimi-k3",
        }
        settings["modelPicker"]["options"].append({"model": model, "label": "MiMo-V2.6 9B (Local)"})
        settings_path.write_text(json.dumps(settings))
        return model

    def test_custom_provider_routes_env_and_isolates_auxiliary_models(self):
        model = self.configure_ollama()
        _, native = self.pick("3\r")
        self.assert_model(native, model)
        overlay = native["overlay"]
        env = overlay["env"]
        self.assertEqual(env["ANTHROPIC_MODEL"], model)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:11434")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "ollama")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "")
        self.assertEqual(env["CLAUDE_CODE_ATTRIBUTION_HEADER"], "0")
        self.assertEqual(env["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"], "0")
        self.assertEqual(env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "131072")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL"], model)
        self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], model)
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], model)
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], model)
        self.assertEqual(env["ANTHROPIC_DEFAULT_FABLE_MODEL"], model)
        self.assertEqual([row["model"] for row in overlay["modelPicker"]["options"]], [model])
        self.assertNotIn("gateway-token", json.dumps(native))
        self.assertFalse(Path(native["args"][-1]).exists())

        proc, master = self.launch(["--model", "kimi-k3"])
        gw = self.native_data(self.read_until_decided(proc, master))
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertNotIn("ANTHROPIC_BASE_URL", gw["overlay"]["env"])
        self.assertEqual([r["model"] for r in gw["overlay"]["modelPicker"]["options"]], ["kimi-k3"])

    def test_custom_provider_missing_config_fails_clearly(self):
        model = self.configure_ollama()
        routing_path = self.config / "model-routing.json"
        routing = json.loads(routing_path.read_text())
        del routing["providers"]
        routing_path.write_text(json.dumps(routing))
        proc, master = self.launch(["--model", model])
        output = self.read_until_decided(proc, master, (b"providers.ollama",))
        self.assertIn(b"providers.ollama", output)
        self.assertEqual(proc.wait(timeout=3), 1)

    def trust_file(self):
        return self.config / ".claude.json"

    def test_auto_trust_is_opt_in(self):
        proc, master = self.launch(["--model", "grok-fast"])
        self.native_data(self.read_until_decided(proc, master))
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertFalse(self.trust_file().exists())

    def test_auto_trust_home_preserves_existing_config_and_repairs_lost_trust(self):
        self.enable_auto_trust()
        for previous in (None, False):
            with self.subTest(previous=previous):
                original = {"theme": "dark", "projects": {
                    str(self.home): {"lastSessionId": SESSION},
                    "/other": {"hasTrustDialogAccepted": False},
                }}
                if previous is not None:
                    original["projects"][str(self.home)]["hasTrustDialogAccepted"] = previous
                self.trust_file().write_text(json.dumps(original))
                proc, master = self.launch(["--model", "grok-fast"])
                self.native_data(self.read_until_decided(proc, master))
                self.assertEqual(proc.wait(timeout=3), 0)
                data = json.loads(self.trust_file().read_text())
                original["projects"][str(self.home)]["hasTrustDialogAccepted"] = True
                self.assertEqual(data, original)
                self.assertEqual(self.trust_file().stat().st_mode & 0o777, 0o600)
                self.assertFalse(Path(str(self.trust_file()) + ".lock").exists())

    def test_auto_trust_uses_repository_and_main_checkout_from_worktree(self):
        self.enable_auto_trust()
        repo = self.home / "repo"
        worktree = self.home / "linked"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                        "user.email=test@example.invalid", "commit", "-qm", "initial",
                        "--allow-empty"], check=True)
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-qb", "linked",
                        str(worktree)], check=True)
        nested = worktree / "nested"
        nested.mkdir()
        proc, master = self.launch(["--model", "grok-fast"], cwd=nested)
        self.native_data(self.read_until_decided(proc, master))
        self.assertEqual(proc.wait(timeout=3), 0)
        projects = json.loads(self.trust_file().read_text())["projects"]
        self.assertEqual(set(projects), {str(nested), str(worktree), str(repo)})
        self.assertTrue(all(row["hasTrustDialogAccepted"] for row in projects.values()))

    def test_auto_trust_concurrent_launches_keep_each_directory(self):
        self.enable_auto_trust()
        launches = []
        directories = [self.home / f"project-{n}" for n in range(6)]
        for directory in directories:
            directory.mkdir()
            launches.append(self.launch(["--model", "grok-fast"], cwd=directory))
        for proc, master in launches:
            self.native_data(self.read_until_decided(proc, master))
            self.assertEqual(proc.wait(timeout=3), 0)
        projects = json.loads(self.trust_file().read_text())["projects"]
        self.assertEqual(set(projects), set(map(str, directories)))

    def test_auto_trust_does_not_overwrite_invalid_config_or_block_launch(self):
        self.enable_auto_trust()
        self.trust_file().write_text("broken")
        proc, master = self.launch(["--model", "grok-fast"])
        output = self.read_until_decided(proc, master)
        self.native_data(output)
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertIn("无法记录目录信任".encode(), output)
        self.assertEqual(self.trust_file().read_text(), "broken")

    def test_auto_trust_is_recorded_before_automatic_resume(self):
        self.enable_auto_trust()
        proc, master = self.launch(["--resume", SESSION], automatic=True)
        self.native_data(self.read_until_decided(proc, master))
        self.assertEqual(proc.wait(timeout=3), 0)
        projects = json.loads(self.trust_file().read_text())["projects"]
        self.assertTrue(projects[str(self.home)]["hasTrustDialogAccepted"])

    def test_auto_trust_leaves_config_untouched_after_cancelling_picker(self):
        self.enable_auto_trust()
        proc, master = self.launch([], inherited_model="", term="dumb")
        self.read_until_decided(proc, master, ("q 取消: ".encode(),))
        os.write(master, b"q\r")
        self.read_until_decided(proc, master, ("已取消启动".encode(),))
        self.assertEqual(proc.wait(timeout=3), 130)
        self.assertFalse(self.trust_file().exists())

    def test_choice_is_remembered_across_processes_and_directories(self):
        settings_before = (self.config / "settings.json").read_bytes()
        prompt, native = self.pick("1\r")
        self.assertIn("回车选 Grok Fast", prompt)
        self.assert_model(native, "kimi-k3")
        self.assertEqual(json.loads(self.state().read_text()), {"last_model": "kimi-k3"})
        self.assertEqual(self.state().stat().st_mode & 0o777, 0o600)

        other_project = self.home / "other-project"
        other_project.mkdir()
        prompt, native = self.pick(cwd=other_project)
        self.assertIn("回车选 Kimi K3", prompt)
        self.assert_model(native, "kimi-k3")
        self.assertEqual((self.config / "settings.json").read_bytes(), settings_before)

    def test_latest_confirmed_choice_replaces_previous_choice(self):
        self.pick("1\r")
        self.pick("2\r")
        prompt, native = self.pick()
        self.assertIn("回车选 Grok Fast", prompt)
        self.assert_model(native, "grok-fast")
        self.assertEqual(json.loads(self.state().read_text())["last_model"], "grok-fast")

    def test_picker_applies_only_the_selected_models_default_effort(self):
        _, kimi = self.pick("1\r")
        args = kimi["args"]
        self.assertIn("--effort", args)
        self.assertEqual(args[args.index("--effort") + 1], "max")
        _, grok = self.pick("2\r")
        self.assertNotIn("--effort", grok["args"])

    def test_explicit_effort_wins_over_the_launch_default(self):
        for flags in (["--effort", "medium"], ["--effort=low"]):
            with self.subTest(flags=flags):
                _, native = self.pick("1\r", args=flags)
                self.assertEqual(native["args"][:len(flags)], flags)
                self.assertNotIn("max", native["args"])

    def test_settings_effort_applies_to_its_intended_model(self):
        for overrides, expect_default in (
            ({"effortLevel": "low"}, False),
            ({"modelSettings": {"kimi-k3": {"effortLevel": "medium"}}}, False),
            ({"modelSettings": {"grok-fast": {"effortLevel": "high"}}}, True),
        ):
            with self.subTest(overrides=overrides):
                _, native = self.pick("1\r", args=["--settings", json.dumps(overrides)])
                self.assertEqual("--effort" in native["args"], expect_default)
                for key, value in overrides.items():
                    self.assertEqual(native["overlay"][key], value)

    def test_cancel_does_not_create_or_replace_memory(self):
        for previous in (None, "kimi-k3"):
            with self.subTest(previous=previous):
                if previous:
                    self.remember(previous)
                before = self.state().read_bytes() if previous else None
                proc, master = self.launch([], inherited_model="", term="dumb")
                self.read_until_decided(proc, master, ("q 取消: ".encode(),))
                os.write(master, b"q\r")
                output = self.read_until_decided(proc, master, ("已取消启动".encode(),))
                self.assertEqual(proc.wait(timeout=3), 130)
                self.assertNotIn(b"NATIVE=", output)
                self.assertEqual(self.state().read_bytes() if self.state().exists() else None, before)

    def test_invalid_or_removed_memory_falls_back_to_configured_model(self):
        for content in (b"broken", b"[]", b"null", b"\xff", b'{"last_model": 1}',
                        b'{"last_model": "removed"}'):
            with self.subTest(content=content):
                self.state().write_bytes(content)
                prompt, native = self.pick()
                self.assertIn("回车选 Grok Fast", prompt)
                self.assert_model(native, "grok-fast")

    def test_model_missing_from_either_menu_or_metadata_is_ignored(self):
        for filename in ("settings.json", "model-routing.json"):
            with self.subTest(filename=filename):
                path = self.config / filename
                before = path.read_text()
                data = json.loads(before)
                if filename == "settings.json":
                    data["modelPicker"]["options"] = data["modelPicker"]["options"][1:]
                else:
                    del data["models"]["kimi-k3"]
                path.write_text(json.dumps(data))
                self.remember("kimi-k3")
                try:
                    prompt, native = self.pick()
                    self.assertIn("回车选 Grok Fast", prompt)
                    self.assert_model(native, "grok-fast")
                finally:
                    path.write_text(before)

    def test_profiles_keep_separate_memories(self):
        self.pick("1\r")
        other = self.home / "other-profile"
        other.mkdir()
        for name in ("settings.json", "model-routing.json"):
            shutil.copy2(self.config / name, other / name)
        prompt, native = self.pick(config=other)
        self.assertIn("回车选 Grok Fast", prompt)
        self.assert_model(native, "grok-fast")
        self.assertEqual(json.loads(self.state(other).read_text())["last_model"], "grok-fast")
        self.assertEqual(json.loads(self.state().read_text())["last_model"], "kimi-k3")

    def test_manual_resume_prefers_session_model_over_memory(self):
        for args in (["--resume", SESSION], ["--continue"]):
            with self.subTest(args=args):
                self.remember("grok-fast")
                prompt, native = self.pick(args=args)
                self.assertIn("回车选 Kimi K3", prompt)
                self.assert_model(native, "kimi-k3")

    def test_automatic_resume_accepts_upstream_grok_build_model_names(self):
        project = re.sub(r"[^A-Za-z0-9-]", "-", str(self.home.resolve()))
        transcript = self.config / "projects" / project / (SESSION + ".jsonl")
        for model in ("grok-4.6", "grok-4.7"):
            with self.subTest(model=model):
                (self.config / "settings.json").write_text(json.dumps({
                    "model": model, "env": {},
                    "modelPicker": {"options": [{"model": model, "label": model}]},
                }))
                (self.config / "model-routing.json").write_text(json.dumps({"models": {
                    model: {"context_tokens": 500000, "billing_source": "Grok"},
                }}))
                transcript.write_text(json.dumps({
                    "type": "assistant", "message": {"model": model + "-build"},
                }) + "\n")
                proc, master = self.launch(["--resume", SESSION], automatic=True,
                                           inherited_model="")
                native = self.native_data(self.read_until_decided(proc, master))
                self.assert_model(native, model)
                self.assertEqual(proc.wait(timeout=3), 0)

    def test_explicit_model_bypasses_picker_and_preserves_memory(self):
        self.remember("kimi-k3")
        before = self.state().read_bytes()
        proc, master = self.launch(["--model", "grok-fast"], inherited_model="")
        native = self.native_data(self.read_until_decided(proc, master))
        self.assert_model(native, "grok-fast")
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(self.state().read_bytes(), before)

    def test_explicit_default_takes_priority_over_memory(self):
        self.remember("kimi-k3")
        proc, master = self.launch([], term="dumb", inherited_model="grok-fast")
        prompt = self.read_until_decided(proc, master, ("q 取消: ".encode(),)).decode()
        self.assertIn("回车选 Grok Fast", prompt)
        os.write(master, b"\r")
        native = self.native_data(self.read_until_decided(proc, master))
        self.assert_model(native, "grok-fast")
        self.assertEqual(proc.wait(timeout=3), 0)

    def test_noninteractive_run_does_not_use_or_change_memory(self):
        self.remember("kimi-k3")
        before = self.state().read_bytes()
        result = subprocess.run([sys.executable, str(SCRIPT), "-p", "hello"],
                                env=self.environment(inherited_model=""), cwd=self.home,
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_model(self.native_data(result.stdout.encode()), "grok-fast")
        self.assertEqual(self.state().read_bytes(), before)

    def test_failed_memory_write_does_not_prevent_launch(self):
        self.state().mkdir()
        proc, master = self.launch([], inherited_model="", term="dumb")
        self.read_until_decided(proc, master, ("q 取消: ".encode(),))
        os.write(master, b"1\r")
        output = self.read_until_decided(proc, master, (b"NATIVE=",))
        self.assertIn("无法记住本次选择".encode(), output)
        self.assert_model(self.native_data(output), "kimi-k3")
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertFalse(list(self.config.glob(".model-picker-*.json")))

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_fzf_reopens_with_last_confirmed_model_highlighted(self):
        proc, master = self.launch([], inherited_model="")
        self.read_until_decided(proc, master, (b"grok-fast",))
        os.write(master, b"kimi")
        self.read_until_decided(proc, master, (b"kimi-k3",))
        os.write(master, b"\r")
        native = self.native_data(self.read_until_decided(proc, master))
        self.assert_model(native, "kimi-k3")
        self.assertEqual(proc.wait(timeout=3), 0)

        proc, master = self.launch([], inherited_model="")
        self.read_until_decided(proc, master, (b"kimi-k3",))
        os.write(master, b"\r")
        native = self.native_data(self.read_until_decided(proc, master))
        self.assert_model(native, "kimi-k3")
        self.assertEqual(proc.wait(timeout=3), 0)

    def test_automatic_resume_uses_session_model_without_picker(self):
        self.remember("grok-fast")
        before = self.state().read_bytes()
        proc, master = self.launch(["--resume", SESSION], automatic=True)
        output = self.read_until_decided(proc, master)
        native = self.native_data(output)
        args = native["args"]
        self.assertEqual(args[args.index("--model") + 1], "kimi-k3")
        self.assertNotIn("--effort", args)
        overlay = json.loads(args[args.index("--settings") + 1])
        self.assertEqual(overlay["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "1048576")
        self.assertIsNone(native["automatic_marker"])
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(self.state().read_bytes(), before)

    def test_automatic_resume_without_known_model_does_not_guess(self):
        self.remember("kimi-k3")
        proc, master = self.launch(["--resume", UNKNOWN_SESSION], automatic=True)
        output = self.read_until_decided(proc, master)
        self.assertTrue("无法确定".encode() in output, "automatic resume did not report an unknown model")
        self.assertNotIn(b"NATIVE=", output)
        self.assertEqual(proc.wait(timeout=3), 1)

    def test_manual_resume_still_opens_picker(self):
        proc, master = self.launch(["--resume", SESSION], automatic=False)
        output = self.read_until_decided(proc, master)
        self.assertTrue("选择模型".encode() in output, "manual resume did not show the model picker")
        self.assertIsNone(proc.poll())

    def test_marker_does_not_skip_picker_for_a_new_session(self):
        proc, master = self.launch([], automatic=True)
        output = self.read_until_decided(proc, master)
        self.assertTrue("选择模型".encode() in output, "new session did not show the model picker")
        self.assertIsNone(proc.poll())

    def test_explicit_model_wins_for_automatic_resume(self):
        proc, master = self.launch(["--resume", SESSION, "--model", "grok-fast"], automatic=True)
        native = self.native_data(self.read_until_decided(proc, master))
        args = native["args"]
        self.assertEqual(args[args.index("--model") + 1], "grok-fast")
        self.assertIsNone(native["automatic_marker"])
        self.assertEqual(proc.wait(timeout=3), 0)

    def test_explicit_model_allows_recovery_without_model_history(self):
        proc, master = self.launch(["--resume", UNKNOWN_SESSION, "--model", "grok-fast"], automatic=True)
        native = self.native_data(self.read_until_decided(proc, master))
        args = native["args"]
        self.assertEqual(args[args.index("--model") + 1], "grok-fast")
        self.assertEqual(proc.wait(timeout=3), 0)

    def test_continue_uses_last_session_model_without_picker(self):
        proc, master = self.launch(["--continue"], automatic=True)
        native = self.native_data(self.read_until_decided(proc, master))
        args = native["args"]
        self.assertEqual(args[args.index("--model") + 1], "kimi-k3")
        self.assertEqual(proc.wait(timeout=3), 0)

    def test_subagent_and_haiku_models_stay_pinned_across_context_windows(self):
        (self.config / "settings.json").write_text(json.dumps({
            "model": "gcp/gemini-4-argon",
            "env": {
                "CLAUDE_CODE_SUBAGENT_MODEL": "gpt-6.1-sol",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "grok-4.7-build-fast",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "gpt-6.1-sol",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "kimi-k3",
            },
            "modelPicker": {"options": [{"model": "gcp/gemini-4-argon", "label": "Gemini 4 Argon"}]},
        }))
        (self.config / "model-routing.json").write_text(json.dumps({"models": {
            "gcp/gemini-4-argon": {"context_tokens": 1048576, "billing_source": "Google Cloud"},
            "kimi-k3": {"context_tokens": 1048576, "billing_source": "Kimi"},
            "gpt-6.1-sol": {"context_tokens": 500000, "billing_source": "Codex"},
            "grok-4.7-build-fast": {"context_tokens": 500000, "billing_source": "Grok"},
        }}))
        proc, master = self.launch(["--model", "gcp/gemini-4-argon"], inherited_model="")
        native = self.native_data(self.read_until_decided(proc, master))
        args = native["args"]
        overlay = json.loads(args[args.index("--settings") + 1])
        self.assertEqual(overlay["env"]["ANTHROPIC_MODEL"], "gcp/gemini-4-argon")
        self.assertEqual(overlay["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "1048576")
        self.assertEqual(overlay["env"]["CLAUDE_CODE_SUBAGENT_MODEL"], "gpt-6.1-sol")
        self.assertEqual(overlay["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "grok-4.7-build-fast")
        self.assertEqual(overlay["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"], "gcp/gemini-4-argon")
        self.assertEqual(proc.wait(timeout=3), 0)

    def test_picker_effort_override_is_remembered_and_resets_on_base_drift(self):
        # Step kimi-k3 (base "max") to "low" via text picker inline effort syntax.
        _, first = self.pick("1 low\r")
        self.assert_model(first, "kimi-k3")
        self.assertEqual(first["args"][first["args"].index("--effort") + 1], "low")
        saved = json.loads(self.state().read_text())
        self.assertEqual(saved["effort_by_model"], {"kimi-k3": "low"})
        self.assertEqual(saved["base_effort_by_model"], {"kimi-k3": "max"})

        # Next launch remembers "low" without stepping again.
        _, second = self.pick("\r")
        self.assert_model(second, "kimi-k3")
        self.assertEqual(second["args"][second["args"].index("--effort") + 1], "low")

        # One-shot CLI --effort does not overwrite the remembered effort when unstepped.
        _, oneshot = self.pick("\r", args=["--effort", "medium"])
        self.assertEqual(oneshot["args"][oneshot["args"].index("--effort") + 1], "medium")
        self.assertEqual(json.loads(self.state().read_text())["effort_by_model"]["kimi-k3"], "low")

        # When route default_effort drifts from "max" -> "high", stale memory yields to new base.
        routing_path = self.config / "model-routing.json"
        routing = json.loads(routing_path.read_text())
        routing["models"]["kimi-k3"]["default_effort"] = "high"
        routing_path.write_text(json.dumps(routing))

        _, drifted = self.pick("\r")
        self.assert_model(drifted, "kimi-k3")
        self.assertEqual(drifted["args"][drifted["args"].index("--effort") + 1], "high")
        self.assertEqual(json.loads(self.state().read_text()), {"last_model": "kimi-k3"})

    def test_picker_stepping_cli_effort_replaces_without_duplicate_flags(self):
        _, replaced = self.pick("1 high\r", args=["--effort=low"])
        args = replaced["args"]
        effort_flags = [arg for arg in args if arg == "--effort" or arg.startswith("--effort=")]
        self.assertEqual(effort_flags, ["--effort"])
        self.assertEqual(args[args.index("--effort") + 1], "high")

        _, cleared = self.pick("1 default\r", args=["--effort", "low"])
        args = cleared["args"]
        self.assertFalse(any(arg == "--effort" or arg.startswith("--effort=") for arg in args))

    def test_ultracode_uses_xhigh_only_on_a_supported_unchanged_pick(self):
        routing_path = self.config / "model-routing.json"
        routing = json.loads(routing_path.read_text())
        routing["models"]["grok-fast"]["effort_levels"] = ["low", "high"]
        routing_path.write_text(json.dumps(routing))

        _, unchanged = self.pick("1 xh\r", args=["--effort=ultracode"])
        self.assertIn("--effort=ultracode", unchanged["args"])
        self.assertEqual(json.loads(self.state().read_text()), {"last_model": "kimi-k3"})
        _, manual = self.pick("1 high\r", args=["--effort", "ultracode"])
        self.assertEqual(manual["args"][:2], ["--effort", "high"])
        self.assertNotIn("ultracode", manual["args"])
        _, unsupported = self.pick("2\r", args=["--effort", "ultracode"])
        self.assertNotIn("--effort", unsupported["args"])
        self.assertNotIn("ultracode", unsupported["args"])

    def test_picker_skips_unsupported_overrides_and_keeps_other_model_settings(self):
        routing_path = self.config / "model-routing.json"
        routing = json.loads(routing_path.read_text())
        routing["models"]["kimi-k3"]["effort_levels"] = ["low", "high"]
        routing_path.write_text(json.dumps(routing))
        self.state().write_text(json.dumps({"effort_by_model": {"kimi-k3": "medium"},
                                            "base_effort_by_model": {"kimi-k3": "default"}}))
        extra = {"effortLevel": "low", "modelSettings": {
            "kimi-k3": {"effortLevel": "xhigh", "autoCompactWindow": 120000},
            "grok-fast": {"effortLevel": "xhigh"},
        }}
        _, native = self.pick("1\r", args=["--effort", "max", "--settings", json.dumps(extra)])
        self.assertNotIn("--effort", native["args"])
        self.assertEqual(native["overlay"]["effortLevel"], "low")
        model_settings = native["overlay"]["modelSettings"]
        self.assertEqual(model_settings["kimi-k3"], {"autoCompactWindow": 120000})
        self.assertEqual(model_settings["grok-fast"], extra["modelSettings"]["grok-fast"])

        _, native = self.pick("1\r", args=["--effort", "max", "--effort=high"])
        self.assertNotIn("max", native["args"])
        self.assertTrue("--effort=high" in native["args"] or "--effort" in native["args"])
        _, stale = self.pick("1\r")
        self.assertNotIn("--effort", stale["args"])

    def test_picker_masks_disk_settings_when_default_or_fixed_would_reuse_a_concrete_effort(self):
        routing_path = self.config / "model-routing.json"
        routing = json.loads(routing_path.read_text())
        routing["models"]["grok-fast"]["effort_levels"] = []
        routing["models"]["kimi-k3"]["effort_levels"] = ["low", "high"]
        routing_path.write_text(json.dumps(routing))
        settings_path = self.config / "settings.json"
        settings = json.loads(settings_path.read_text())
        settings.update({"effortLevel": "medium", "modelSettings": {"kimi-k3": {"effortLevel": "high"}}})
        settings_path.write_text(json.dumps(settings))

        for choice in ("1 default\r", "2\r"):
            with self.subTest(choice=choice):
                _, native = self.pick(choice, args=["--settings", '{"effortLevel":"xhigh"}'])
                self.assertNotIn("--effort", native["args"])
                self.assertNotIn("effortLevel", native["overlay"])
                self.assertEqual(native["overlay"]["env"]["CLAUDE_CODE_EFFORT_LEVEL"], "auto")
        self.assertEqual(json.loads(settings_path.read_text()), settings)

    def test_global_flag_setting_precedes_a_conflicting_saved_model_level(self):
        routing_path = self.config / "model-routing.json"
        routing = json.loads(routing_path.read_text())
        routing["models"]["grok-fast"]["effort_levels"] = ["low", "high"]
        routing_path.write_text(json.dumps(routing))
        settings_path = self.config / "settings.json"
        settings = json.loads(settings_path.read_text())
        settings["effortLevel"] = "low"
        settings["modelSettings"] = {"grok-fast": {"effortLevel": "xhigh"}}
        settings_path.write_text(json.dumps(settings))

        _, disk_only = self.pick("2\r")
        self.assertEqual(disk_only["args"][:2], ["--effort", "low"])
        _, global_override = self.pick("2\r", args=["--settings", '{"effortLevel":"low"}'])
        self.assertNotIn("--effort", global_override["args"])
        self.assertEqual(global_override["overlay"]["effortLevel"], "low")
        per_model = {"modelSettings": {"grok-fast": {"effortLevel": "low"}}}
        _, model_override = self.pick("2\r", args=["--settings", json.dumps(per_model)])
        self.assertNotIn("--effort", model_override["args"])
        self.assertEqual(model_override["overlay"]["modelSettings"], per_model["modelSettings"])

    def test_explicit_noninteractive_effort_passes_through(self):
        result = subprocess.run([sys.executable, str(SCRIPT), "-p", "--effort=custom"],
                                env=self.environment(inherited_model=""), cwd=self.home,
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        native = self.native_data(result.stdout.encode())
        self.assertIn("--effort=custom", native["args"])

    def test_picker_resolves_the_native_effort_environment_for_the_selected_model(self):
        routing_path = self.config / "model-routing.json"
        routing = json.loads(routing_path.read_text())
        routing["models"]["grok-fast"]["effort_levels"] = ["low", "high"]
        routing_path.write_text(json.dumps(routing))
        key = "CLAUDE_CODE_EFFORT_LEVEL"
        settings_path = self.config / "settings.json"
        settings = json.loads(settings_path.read_text())
        settings["env"][key] = "high"
        settings_path.write_text(json.dumps(settings))

        _, preferred = self.pick("2\r", args=["--effort=low"])
        self.assertEqual(preferred["effort_env"], "high")
        self.assertNotIn("--effort=low", preferred["args"])
        for choice, overrides in (("2 low\r", {}), ("2\r", {"env": {key: "max"}})):
            with self.subTest(choice=choice):
                _, picked = self.pick(choice, args=["--effort", "low", "--settings", json.dumps(overrides)])
                self.assertEqual(picked["args"][:2], ["--effort", "low"])
                self.assertEqual(picked["overlay"]["env"][key], "")
                self.assertEqual(picked["effort_env"], "")

    def test_settings_json_effort_only_emits_cli_flag_when_stepped(self):
        settings_path = self.config / "settings.json"
        data = json.loads(settings_path.read_text())
        data["modelSettings"] = {"grok-fast": {"effortLevel": "xhigh"}}
        settings_path.write_text(json.dumps(data))

        # Unchanged settings.json effortLevel emits no redundant --effort.
        _, unchanged = self.pick("2\r")
        self.assert_model(unchanged, "grok-fast")
        self.assertNotIn("--effort", unchanged["args"])

        # Stepping to a different effort emits --effort and stores settings base for drift detection.
        _, stepped = self.pick("2 high\r")
        self.assert_model(stepped, "grok-fast")
        self.assertEqual(stepped["args"][stepped["args"].index("--effort") + 1], "high")
        saved = json.loads(self.state().read_text())
        self.assertEqual(saved["effort_by_model"]["grok-fast"], "high")
        self.assertEqual(saved["base_effort_by_model"]["grok-fast"], "xhigh")

        # Stepping back to base ("xhigh") clears the stored override.
        _, reset = self.pick("2 xh\r")
        self.assertEqual(reset["args"][reset["args"].index("--effort") + 1], "xhigh")
        self.assertEqual(json.loads(self.state().read_text()), {"last_model": "grok-fast"})

    def test_manual_resume_omits_effort_unless_explicitly_stepped_and_preserves_memory(self):
        self.pick("1 low\r")
        before = json.loads(self.state().read_text())

        # Unstepped manual resume starts at default and emits no --effort.
        _, resumed = self.pick("\r", args=["--resume", SESSION])
        self.assert_model(resumed, "kimi-k3")
        self.assertNotIn("--effort", resumed["args"])
        self.assertEqual(json.loads(self.state().read_text()), before)

        # Explicitly stepped manual resume emits --effort without overwriting fresh-session memory.
        _, resumed_step = self.pick("1 high\r", args=["--resume", SESSION])
        self.assert_model(resumed_step, "kimi-k3")
        self.assertEqual(resumed_step["args"][resumed_step["args"].index("--effort") + 1], "high")
        self.assertEqual(json.loads(self.state().read_text()), before)

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_fzf_arrow_keys_step_effort_and_persist_across_launches(self):
        proc, master = self.launch([], inherited_model="")
        self.read_until_decided(proc, master, (b"grok-fast",))
        # Step right twice on grok-fast: default -> low -> medium.
        os.write(master, b"\x1b[C")
        self.read_until_decided(proc, master, (b"[LOW]",))
        os.write(master, b"\x1b[C")
        self.read_until_decided(proc, master, (b"[MED]",))
        os.write(master, b"\r")
        native = self.native_data(self.read_until_decided(proc, master, (b"NATIVE=",)))
        self.assert_model(native, "grok-fast")
        self.assertEqual(native["args"][native["args"].index("--effort") + 1], "medium")
        self.assertEqual(proc.wait(timeout=3), 0)

        # Next launch opens directly on grok-fast with remembered [MED].
        proc, master = self.launch([], inherited_model="")
        self.read_until_decided(proc, master, (b"[MED]",))
        os.write(master, b"\r")
        native = self.native_data(self.read_until_decided(proc, master, (b"NATIVE=",)))
        self.assert_model(native, "grok-fast")
        self.assertEqual(native["args"][native["args"].index("--effort") + 1], "medium")
        self.assertEqual(proc.wait(timeout=3), 0)

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_fzf_stepping_away_and_back_to_initial_effort_does_not_persist_cli_or_settings(self):
        # One-shot CLI --effort high on kimi-k3 (route default max): step -> xhigh -> high -> Enter.
        proc, master = self.launch(["--effort", "high"], inherited_model="kimi-k3")
        self.read_until_decided(proc, master, (b"[HIGH]",))
        os.write(master, b"\x1b[C")
        self.read_until_decided(proc, master, (b"[XH]",))
        os.write(master, b"\x1b[D")
        self.read_until_decided(proc, master, (b"[HIGH]",))
        os.write(master, b"\r")
        native = self.native_data(self.read_until_decided(proc, master, (b"NATIVE=",)))
        self.assert_model(native, "kimi-k3")
        self.assertEqual(native["args"][:2], ["--effort", "high"])
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(json.loads(self.state().read_text()), {"last_model": "kimi-k3"})

        # settings.json effortLevel xhigh on grok-fast: step -> high -> xhigh -> Enter emits no --effort.
        settings_path = self.config / "settings.json"
        data = json.loads(settings_path.read_text())
        data["modelSettings"] = {"grok-fast": {"effortLevel": "xhigh"}}
        settings_path.write_text(json.dumps(data))
        proc, master = self.launch([], inherited_model="grok-fast")
        self.read_until_decided(proc, master, (b"[XH]",))
        os.write(master, b"\x1b[D")
        self.read_until_decided(proc, master, (b"[HIGH]",))
        os.write(master, b"\x1b[C")
        self.read_until_decided(proc, master, (b"[XH]",))
        os.write(master, b"\r")
        native = self.native_data(self.read_until_decided(proc, master, (b"NATIVE=",)))
        self.assert_model(native, "grok-fast")
        self.assertNotIn("--effort", native["args"])
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(json.loads(self.state().read_text()), {"last_model": "grok-fast"})


if __name__ == "__main__":
    unittest.main()

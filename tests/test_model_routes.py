"""Local-only route discovery, command formation and credential isolation."""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import all_launcher as al
import codex_route
import model_catalog as mc
import usage_history as uh


class RouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.env = {"HOME": str(self.home)}

    def put(self, name, text):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if isinstance(text, str) else json.dumps(text), encoding="utf-8")
        return path

    def test_mcode_history_prefers_actual_call_over_saved_default(self):
        db = self.home / "state.sqlite"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE local_runtime_sessions (session_id TEXT, extra_data_json TEXT)")
            conn.execute("INSERT INTO local_runtime_sessions VALUES (?, ?)",
                         ("session", json.dumps({"effectiveModel": "native/default"})))
            conn.execute("CREATE TABLE local_runtime_token_usage (session_id TEXT, model TEXT, ts INTEGER)")
            conn.executemany("INSERT INTO local_runtime_token_usage VALUES (?,?,?)", [
                ("session", "native/default", 1), ("session", "custom_provider:gw/org/alpha", 2),
                ("session", "", 3), ("other", "wrong", 4)])
        conn.close()
        opts = {"home": self.home, "env": self.env, "mcode_db": db}
        self.assertEqual(uh._parse_session_model("m", "session", db, **opts),
                         ("", "custom_provider:gw/org/alpha"))
        self.assertEqual(uh.aid.extract_mcode_identity(db_path=db, session_id="session")[0], "native/default")
        wal = Path(str(db) + "-wal")
        wal.write_bytes(b"test")
        self.assertEqual(uh._stat_target("m", "session", db, **opts), wal)

    def test_mcode_routing_including_nested_ids(self):
        self.put(".minimax/config.yaml", """
defaultModel: custom_provider:gw/org/alpha
provider:
  minimax:
    models:
      alpha: {}
custom_provider:
  gw:
    name: Local models
    options: {apiKey: must-not-leak}
    models:
      org/alpha:
        name: Alpha
        limit: {context: 131072}
        thinking: {effortOptions: [low, high], defaultEffort: high}
      alpha: {}
      disabled: {enabled: false}
      antigravity/blocked: {}
""")
        cands, warnings = mc._load_mcode(self.env, self.home)
        self.assertEqual(warnings, [])
        self.assertEqual([c.model_id for c in cands],
                         ["minimax/alpha", "custom_provider:gw/org/alpha", "custom_provider:gw/alpha"])
        self.assertNotIn("must-not-leak", repr(cands))
        self.assertEqual(cands[1].launch_args, ("--model", "custom_provider:gw/org/alpha"))
        self.assertEqual(cands[1].context_window, 131072)
        self.assertTrue(cands[1].is_tool_default)
        self.assertEqual(cands[1].supported_efforts, ("low", "high"))
        self.assertEqual(cands[1].default_effort, "high")
        self.assertEqual(al.parse_manual_spec("m:gw org/alpha", env=self.env).launch_args, cands[1].launch_args)
        self.assertEqual(len(mc._load_mcode(self.env, self.home, include_hidden=True)[0]), 4)

    def test_profile_overrides_provider_without_inventing_a_model_list(self):
        self.put(".codex/config.toml", """
model = "alpha"
[model_providers.relay]
base_url = "http://localhost:8888/v1"
env_key = "EXAMPLE_API_KEY"
[model_providers.secondary]
name = "Secondary"
[profiles.legacy]
model_provider = "relay"
model = "legacy-id"
""")
        self.put(".codex/new.config.toml", """
model_provider = "relay"
model = "alpha"
model_catalog_json = "extra.json"
""")
        self.put(".codex/extra.json", {"models": [{"slug": "beta"}, {"slug": "skip", "hidden": True}]})
        self.put(".codex/other.config.toml", 'model_instructions_file = "lab.md"')
        items, _ = mc._load_codex(self.env, self.home, include_hidden=False)
        self.assertEqual({(i.route, i.model_id) for i in items},
                         {("", "alpha"), ("new", "alpha"), ("new", "beta"), ("legacy", "legacy-id")})
        self.assertEqual(al.parse_manual_spec("x:new org/name", env=self.env).launch_args,
                         ("--profile", "new", "--model", "org/name"))
        self.assertEqual(al.parse_manual_spec("x:secondary beta", env=self.env).launch_args,
                         ("-c", 'model_provider="secondary"', "--model", "beta"))
        with self.assertRaises(ValueError):
            al.parse_manual_spec("x:bad alpha", env=self.env)
        log = self.put("rollout.jsonl", '{"type":"session_meta","payload":{"model_provider":"relay"}}\n'
                       '{"type":"turn_context","payload":{"model":"alpha"}}\n')
        route, mid = uh._parse_codex_fast(log)
        self.assertEqual((route, mid), ("relay", "alpha"))
        log.write_text(log.read_text().replace('"model_provider":', '"instructions":"' + 'a' * 90000 + '","model_provider":'))
        self.assertEqual(uh._parse_codex_fast(log), ("relay", "alpha"))
        self.put(".config/aipane/models.json", "broken")
        self.assertIn("new", mc.codex_routes(self.env, self.home))
        self.assertEqual(uh._match_candidate("x", route, mid, {"x": items}).route, "new")
        self.assertIsNone(uh._match_candidate("x", "missing", mid, {"x": items}))

    def test_codex_profile_key_binding_is_scoped_and_address_pinned(self):
        self.put(".codex/config.toml", """
[model_providers.local]
base_url = "http://127.0.0.1:8317/v1"
env_key = "GATEWAY_API_KEY"
""")
        self.put(".codex/local.config.toml", 'model_provider = "local"\nmodel = "old"')
        self.put(".config/aipane/models.json", {
            "version": 1, "providers": {"gw": {"base_url": "http://127.0.0.1:8317/v1"}},
            "codex_profiles": {"local": {"pi_provider": "gw", "provider": "local", "model": "new",
                                          "env_key": "GATEWAY_API_KEY", "effort": "high"}}})
        self.put(".pi/agent/models.json", {"providers": {"gw": {"baseUrl": "http://127.0.0.1:8317/v1"}}})
        self.put(".pi/agent/auth.json", {"gw": {"type": "api_key", "key": "mock-value"}})
        item = mc._load_codex(self.env, self.home, include_hidden=False)[0][0]
        self.assertEqual(item.model_id, "new")
        cmd = ["codex", *item.launch_args]
        self.assertIn('model_reasoning_effort="high"', cmd)
        env = self.env.copy()
        codex_route.bind_profile("local", cmd, env)
        self.assertEqual(env["GATEWAY_API_KEY"], "mock-value")
        self.assertNotIn("mock-value", al.encode_launch_records([item], env=env))
        for bad in (["other", *cmd[1:]], [*cmd, "--profile", "test"], [*cmd, "-c", "model_provider=other"]):
            with self.assertRaises(ValueError):
                codex_route.bind_profile("local", bad, self.env)
        self.put(".codex/config.toml", '[model_providers.local]\nbase_url = "https://example.org"\nenv_key="GATEWAY_API_KEY"')
        with self.assertRaises(ValueError):
            codex_route.bind_profile("local", cmd, self.env)
        self.assertNotIn("GATEWAY_API_KEY", self.env)

    def test_dsh_native_route_precedence_and_patch(self):
        config = self.put(".dsh/profiles/dsh-tui/cordis.patch.yml", """
- id: dsh-tui
  config: {provider: primary, model: pinned}
- id: agent-default-model
  config: {provider: secondary, model: base}
""")
        self.put(".dsh-tui/model.json", {"provider": "pref", "model": "choice"})
        items, _ = mc._load_dsh(self.env, self.home)
        self.assertEqual([c.model_id for c in items if c.is_tool_default], ["primary/pinned"])
        base = next(c for c in items if c.model_id == "secondary/base")
        _, patch = mc.materialize_launch_args(base, env=self.env)
        body = Path(patch).read_text()
        self.assertIn("- id: dsh-tui", body)
        self.assertIn("- id: agent-default-model", body)
        self.assertEqual(body.count('provider: "secondary"'), 2)
        self.assertEqual(body.count('model: "base"'), 2)
        config.write_text(config.read_text().replace(", model: pinned", ""))
        items, _ = mc._load_dsh(self.env, self.home)
        self.assertEqual([c.model_id for c in items if c.is_tool_default], ["pref/choice"])

    def test_dsh_registered_sidecars_and_patch(self):
        path = self.home / ".dsh/plugins/extra/index.mjs"
        self.put(".dsh/profiles/dsh-tui/cordis.patch.yml", f"""
- id: dsh-tui
  config:
    theme: !!js shouldNeverRun()
- insert:
    - id: extra
      name: {path}
    - id: disabled
      name: disabled
      disabled: true
    - id: second
      config:
        provider: other
        models: [same]
- id: agent-default-model
  config:
    model: same
    provider: local
""")
        self.put(".dsh/plugins/extra/aipane-models.json", {"provider": "local", "models": [
            {"id": "same", "contextWindow": 400000, "efforts": ["low", "high"]},
            {"id": "org/beta"}, {"id": "disabled", "enabled": False}]})
        self.put(".dsh/plugins/disabled/aipane-models.json", {"provider": "hidden", "models": ["hidden"]})
        self.put(".dsh/plugins/inactive/aipane-models.json", {"provider": "inactive", "models": ["ghost"]})
        items, warnings = mc._load_dsh(self.env, self.home)
        self.assertFalse(warnings)
        by_id = {c.model_id: c for c in items}
        self.assertEqual(by_id["local/same"].context_window, 400000)
        self.assertEqual(mc.materialize_launch_args(by_id["local/same"], env=self.env), ())
        self.assertIn("deepseek-official/deepseek-chat", by_id)
        self.assertIn("other/same", by_id)
        for invalid in ("local/deepseek-chat", "inactive/ghost", "hidden/hidden", "local/disabled"):
            self.assertNotIn(invalid, by_id)
        arg, patch = mc.materialize_launch_args(by_id["local/org/beta"], env=self.env)
        self.assertEqual(arg, "--patch")
        self.assertIn('model: "org/beta"', Path(patch).read_text())
        self.assertIn('provider: "local"', Path(patch).read_text())
        self.assertEqual(uh._match_candidate("d", "local", "same", {"d": items}), by_id["local/same"])


if __name__ == "__main__":
    unittest.main()

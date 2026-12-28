import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from aip_web_search.cli import main
from aip_web_search.config import Config, load_config
from aip_web_search.credentials import Credentials
from aip_web_search.engine import SearchEngine
from aip_web_search.errors import SearchError
from aip_web_search.providers import Providers


class FixtureHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, payload, headers, timeout):
        self.calls.append((url, payload, headers, timeout))
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.config = Config(home=self.home, directory=self.home / "config")
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.creds = Credentials(self.config)
        self.creds.set_key("kimi", "test-kimi-key")
        self.creds.set_key("deepseek", "test-deepseek-key")

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def engine(self, responses):
        http = FixtureHttp(responses)
        return SearchEngine(
            self.config,
            credentials=self.creds,
            providers=Providers(self.config, self.creds, http),
        ), http

    def native(self, name, value):
        folder = self.config.native_home(name)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "auth.json").write_text(json.dumps(value))

    def test_parallel_search_preserves_failure_and_actual_source(self):
        engine, http = self.engine([])
        self.native("codex", {"tokens": ["malformed"]})

        def by_url(url, payload, headers, timeout):
            name = "kimi" if "api.kimi.com" in url else "deepseek"
            self.assertEqual(headers["Authorization"], f"Bearer test-{name}-key")
            if name == "kimi":
                raise SearchError("forbidden", "page blocked", status=403)
            return {
                "results": [
                    {"title": "Python", "url": "https://python.org", "summary": "official"},
                    {"title": "duplicate", "url": "https://python.org"},
                ]
            }

        http.post = by_url
        with patch("aip_web_search.credentials.shutil.which", return_value=None):
            result = engine.search("Python", limit=3)
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "deepseek")
        self.assertEqual(result["skipped"], ["codex", "grok", "minimax", "google"])
        self.assertEqual([x["ok"] for x in result["attempts"]], [False, True])
        self.assertEqual(result["attempts"][0]["error"]["http_status"], 403)
        self.assertEqual(
            result["results"],
            [
                {
                    "title": "Python",
                    "url": "https://python.org",
                    "snippet": "official",
                    "provider": "deepseek",
                }
            ],
        )

    def test_explicit_provider_does_not_switch_or_spend_other_credentials(self):
        engine, http = self.engine([SearchError("rate_limited", "quota", status=429)])
        result = engine.search("Python", provider="kimi")
        self.assertFalse(result["ok"])
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(result["attempts"][0]["provider"], "kimi")

    def test_fetch_fallback_and_reported_truncation(self):
        engine, _ = self.engine(
            [
                SearchError("forbidden", "security_risk", status=403),
                {"title": "Article", "content": "x" * 200},
            ]
        )
        result = engine.fetch("https://example.com/article", max_chars=100)
        self.assertEqual(result["provider"], "deepseek")
        self.assertEqual(len(result["content"]), 100)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["content_length"], 200)

    def test_fetch_skips_verification_page_and_reserves_time_for_other_readers(self):
        for page in ("# 403 Forbidden\nNo access", "安全验证\n请稍候", "Just a moment..."):
            with self.subTest(page=page):
                engine, http = self.engine([page, {"content": "real article"}])
                result = engine.fetch("https://example.org", timeout=30)
                self.assertEqual(result["attempts"][0]["error"]["code"], "blocked_page")
                self.assertEqual(result["content"], "real article")
                self.assertEqual(result["provider"], "deepseek")
                self.assertEqual(len(http.calls), 2)
                self.assertLessEqual(http.calls[0][3], 15)
                self.assertGreater(http.calls[1][3], 15)

    def test_fetch_stops_after_valid_article_about_403_errors(self):
        article = "# How to fix 403 Forbidden\nAccess denied is a common error."
        engine, http = self.engine([article])
        result = engine.fetch("https://example.org")
        self.assertEqual(result["content"], article)
        self.assertEqual(len(http.calls), 1)

    def test_native_codex_search_and_open_have_no_generation_request(self):
        self.native(
            "codex", {"tokens": {"access_token": "test-token", "account_id": "test-account"}}
        )
        engine, http = self.engine(
            [
                {"results": [{"url": "https://example.com", "title": "Page"}]},
                {"output": "L0: page text"},
            ]
        )
        self.assertTrue(engine.search("page", provider="codex")["ok"])
        result = engine.fetch("https://example.com", provider="codex")
        self.assertEqual(result["content_format"], "codex_page")
        self.assertIn("search_query", http.calls[0][1]["commands"])
        self.assertEqual(http.calls[1][1]["commands"]["open"], [{"ref_id": "https://example.com"}])
        self.assertNotIn("tools", http.calls[0][1])
        self.assertNotIn("reasoning", http.calls[0][1])
        self.assertEqual(http.calls[0][2]["ChatGPT-Account-Id"], "test-account")

    def test_configured_codex_model_and_effort_apply_to_search_and_fetch(self):
        self.native(
            "codex", {"tokens": {"access_token": "test-token", "account_id": "test-account"}}
        )
        self.config.codex_model = "gpt-6.1-sol"
        self.config.codex_effort = "xhigh"
        engine, http = self.engine(
            [{"results": [{"url": "https://example.com"}]}, {"output": "page text"}]
        )
        self.assertTrue(engine.search("page", provider="codex")["ok"])
        self.assertTrue(engine.fetch("https://example.com", provider="codex")["ok"])
        for _, payload, _, _ in http.calls:
            self.assertEqual(payload["model"], "gpt-6.1-sol")
            self.assertEqual(payload["reasoning"], {"effort": "xhigh"})

    def test_effort_configuration_is_validated_before_network(self):
        path = self.home / "search.toml"
        path.write_text('codex_effort = "xhigh"\ngrok_effort = "xhigh"\n')
        config = load_config(path)
        self.assertEqual(config.codex_effort, "xhigh")
        self.assertEqual(config.grok_effort, "xhigh")
        for name in ("codex_effort", "grok_effort"):
            for value in ('"xigh"', '""', "[]", "true"):
                with self.subTest(name=name, value=value), self.assertRaises(SearchError):
                    path.write_text(f"{name} = {value}\n")
                    load_config(path)

    def test_x_search_uses_only_grok_and_requires_search_evidence(self):
        self.native("grok", {"session": {"key": "test-grok-token", "auth_mode": "web_login"}})
        engine, http = self.engine(
            [
                {
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Found a post.",
                                    "annotations": [
                                        {
                                            "type": "url_citation",
                                            "title": "Post",
                                            "url": "https://x.com/example/status/1",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                    "usage": {"server_side_tool_usage_details": {"x_search_calls": 1}},
                }
            ]
        )
        result = engine.search("post", kind="x")
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "grok")
        self.assertEqual(http.calls[0][1]["tools"], [{"type": "x_search"}])
        self.assertNotIn("reasoning", http.calls[0][1])
        self.assertEqual(result["results"][0]["url"], "https://x.com/example/status/1")
        engine, _ = self.engine([{"output": [], "usage": {}}])
        result = engine.search("post", provider="grok", kind="x")
        self.assertEqual(result["attempts"][0]["error"]["code"], "search_not_performed")

    def test_configured_grok_model_and_effort_apply_to_web_and_x_search(self):
        self.native("grok", {"session": {"key": "test-grok-token", "auth_mode": "web_login"}})
        self.config.grok_model = "grok-4.7"
        self.config.grok_effort = "xhigh"
        for kind in ("web", "x"):
            with self.subTest(kind=kind):
                tool = "x_search" if kind == "x" else "web_search"
                engine, http = self.engine(
                    [
                        {
                            "output": [
                                {
                                    "type": "web_search_call",
                                    "action": {"sources": [{"url": "https://example.com"}]},
                                }
                            ],
                            "usage": {"server_side_tool_usage_details": {f"{tool}_calls": 1}},
                        }
                    ]
                )
                self.assertTrue(engine.search("page", provider="grok", kind=kind)["ok"])
                payload = http.calls[0][1]
                self.assertEqual(payload["model"], "grok-4.7")
                self.assertEqual(payload["reasoning"], {"effort": "xhigh"})
                self.assertEqual(payload["tools"], [{"type": tool}])

    def test_grok_model_resolution_priority_and_fallback(self):
        grok_dir = self.config.native_home("grok")
        grok_dir.mkdir(parents=True, exist_ok=True)
        config_path = grok_dir / "config.toml"

        # 1. No config.toml -> hardcoded fallback
        self.assertEqual(self.config.model("grok"), "grok-4.7")

        # 2. Only [models].default -> uses models.default
        config_path.write_text('[models]\ndefault = "grok-4.8"\n')
        self.assertEqual(self.config.model("grok"), "grok-4.8")

        # 3. [models].web_search overrides [models].default
        config_path.write_text('[models]\nweb_search = "grok-web"\ndefault = "grok-4.8"\n')
        self.assertEqual(self.config.model("grok"), "grok-web")

        # 4. Explicit grok_model overrides both web_search and default
        self.config.grok_model = "grok-explicit"
        self.assertEqual(self.config.model("grok"), "grok-explicit")

        # 5. Empty/whitespace explicit grok_model falls through to TOML
        for blank in ("", "   "):
            with self.subTest(grok_model=blank):
                self.config.grok_model = blank
                self.assertEqual(self.config.model("grok"), "grok-web")
        self.config.grok_model = None

        # 6. Empty/whitespace/non-string web_search falls back to models.default
        for content in (
            '[models]\nweb_search = ""\ndefault = "grok-4.8"\n',
            '[models]\nweb_search = "   "\ndefault = "grok-4.8"\n',
            '[models]\nweb_search = 123\ndefault = "grok-4.8"\n',
            '[models]\nweb_search = true\ndefault = "grok-4.8"\n',
            '[models]\nweb_search = ["grok-web"]\ndefault = "grok-4.8"\n',
        ):
            with self.subTest(content=content):
                config_path.write_text(content)
                self.assertEqual(self.config.model("grok"), "grok-4.8")

        # 7. Missing/non-dict models or invalid default falls back to hardcoded "grok-4.7"
        for content in (
            'other = "value"\n',
            'models = "grok-4.8"\n',
            'models = ["grok-4.8"]\n',
            "models = 42\n",
            "[models]\n",
            '[models]\nweb_search = ""\ndefault = ""\n',
            '[models]\nweb_search = "  "\ndefault = "  "\n',
            "[models]\nweb_search = 1\ndefault = false\n",
        ):
            with self.subTest(content=content):
                config_path.write_text(content)
                self.assertEqual(self.config.model("grok"), "grok-4.7")

    def test_grok_search_uses_native_default_model_when_web_search_unset(self):
        self.native("grok", {"session": {"key": "test-grok-token", "auth_mode": "web_login"}})
        (self.config.native_home("grok") / "config.toml").write_text(
            '[models]\ndefault = "grok-4.9"\n'
        )
        engine, http = self.engine(
            [
                {
                    "output": [
                        {
                            "type": "web_search_call",
                            "action": {"sources": [{"url": "https://example.com"}]},
                        }
                    ],
                    "usage": {"server_side_tool_usage_details": {"web_search_calls": 1}},
                }
            ]
        )
        self.assertTrue(engine.search("page", provider="grok")["ok"])
        self.assertEqual(http.calls[0][1]["model"], "grok-4.9")

    def test_codex_model_resolution_remains_intact(self):
        codex_dir = self.config.native_home("codex")
        codex_dir.mkdir(parents=True, exist_ok=True)
        config_path = codex_dir / "config.toml"

        self.assertEqual(self.config.model("codex"), "gpt-5.5")
        config_path.write_text('model = "gpt-6.3-astra"\n')
        self.assertEqual(self.config.model("codex"), "gpt-6.3-astra")
        for content in ('model = ""\n', 'model = "   "\n', "model = 123\n"):
            with self.subTest(content=content):
                config_path.write_text(content)
                self.assertEqual(self.config.model("codex"), "gpt-5.5")
        self.config.codex_model = "gpt-explicit"
        self.assertEqual(self.config.model("codex"), "gpt-explicit")

    def test_no_key_fallback_from_native_grok_login(self):
        os.environ["XAI_API_KEY"] = "separately-billed-test-key"
        engine, http = self.engine([])
        result = engine.search("query", provider="grok")
        self.assertFalse(result["ok"])
        self.assertEqual(http.calls, [])

    def test_input_validation_happens_before_network(self):
        engine, http = self.engine([])
        for url in ("file:///etc/passwd", "http://127.0.0.1", "https://user:pass@example.com"):
            with self.subTest(url=url), self.assertRaises(SearchError):
                engine.fetch(url)
        with self.assertRaises(SearchError):
            engine.search(" ")
        self.assertEqual(http.calls, [])

    def test_cli_json_failure_has_nonzero_exit_and_no_traceback(self):
        output = io.StringIO()
        with (
            patch("aip_web_search.cli.load_config", return_value=self.config),
            redirect_stdout(output),
        ):
            status = main(["search", "", "--json"])
        result = json.loads(output.getvalue())
        self.assertEqual(status, 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "invalid_query")

    def test_doctor_never_calls_network(self):
        engine, http = self.engine([])
        result = engine.doctor()
        self.assertFalse(result["network_checked"])
        self.assertEqual(result["providers"][0]["state"], "configured")
        self.assertNotIn("test-kimi-key", json.dumps(result))
        self.assertEqual(http.calls, [])


if __name__ == "__main__":
    unittest.main()

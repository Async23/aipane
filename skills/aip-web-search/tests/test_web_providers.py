import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from aip_web_search.cli import main
from aip_web_search.config import PROVIDERS, Config
from aip_web_search.credentials import Credentials
from aip_web_search.engine import SearchEngine
from aip_web_search.errors import SearchError
from aip_web_search.providers import Providers


class WebTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(os.environ, {"PATH": os.environ["PATH"], "HOME": str(home)}, clear=True)
        )
        self.config = Config(home=home)
        self.creds = Credentials(self.config)
        self.http = Mock()
        self.engine = SearchEngine(
            self.config,
            credentials=self.creds,
            providers=Providers(self.config, self.creds, self.http),
        )
        self.enterContext(patch("aip_web_search.antigravity.shutil.which", return_value=None))

    def test_default_and_explicit_capabilities(self):
        self.assertEqual(self.config.providers, PROVIDERS)
        providers = self.engine.doctor()["providers"]
        self.assertEqual(len(providers), 6)
        for name in ("minimax", "google"):
            self.assertEqual(
                next(p["capabilities"] for p in providers if p["provider"] == name), ["search"]
            )
            for failure in [
                self.engine.fetch("https://example.org", provider=name),
                self.engine.search("query", kind="x", provider=name),
            ]:
                self.assertFalse(failure["ok"])
                self.assertEqual(failure["attempts"][0]["error"]["code"], "unsupported_operation")
        self.http.post.assert_not_called()

    def test_auto_fetch_skips_search_only_sources(self):
        self.config.providers = ("minimax", "google", "grok", "kimi")
        self.creds.set_key("kimi", "member-test")
        self.http.post.return_value = "test text"
        result = self.engine.fetch("https://example.org")
        self.assertEqual([a["provider"] for a in result["attempts"]], ["kimi"])
        self.assertTrue(result["ok"])
        self.assertEqual(self.http.post.call_count, 1)

    def test_no_google_over_shared_transport_or_implicit_fallback(self):
        self.config.providers = ("google", "minimax")
        self.creds.set_key("minimax", "member-test")
        self.http.post.return_value = {
            "base_resp": {"status_code": 0},
            "organic": [{"link": "https://example.org"}],
        }
        with patch("aip_web_search.providers.antigravity.web_search") as launch:
            result = self.engine.search("test", allow_google=False)
            self.assertEqual([a["provider"] for a in result["attempts"]], ["minimax"])
            with self.assertRaises(SearchError):
                self.engine.search("test", provider="google", allow_google=False)
            launch.assert_not_called()

    def test_minimax_only_uses_a_dedicated_subscription_key(self):
        os.environ["MINIMAX_API_KEY"] = "separate-billing"
        self.creds.set_key("kimi", "kimi-only")
        result = self.engine.search("test", provider="minimax")
        self.assertEqual(result["attempts"][0]["error"]["code"], "missing_credentials")
        self.http.post.assert_not_called()
        self.creds.set_key("minimax", "member-test")
        self.assertEqual(self.creds.get("minimax").token, "member-test")
        self.assertEqual(self.creds.get("kimi").token, "kimi-only")
        os.environ["AIP_WEB_SEARCH_MINIMAX_API_KEY"] = "different-member"
        self.assertEqual(self.creds.get("minimax").token, "different-member")
        self.assertNotIn("different-member", json.dumps(self.engine.doctor()))

    def test_minimax_protocol_and_normalization(self):
        self.creds.set_key("minimax", "member-test")
        row = {
            "title": "Site",
            "link": "https://example.org/a",
            "date": "2026-01-01",
            "snippet": "text",
        }
        self.http.post.return_value = {
            "base_resp": {"status_code": 0},
            "organic": [
                None,
                {"link": "https://[bad"},
                row,
                row,
                {"link": "https://example.com"},
                {"link": "https://example.edu"},
            ],
        }
        result = self.engine.search("python", provider="minimax", limit=2, timeout=8)
        self.assertTrue(result["ok"])
        endpoint, payload, headers, budget = self.http.post.call_args.args
        self.assertEqual(endpoint, "https://api.minimax.cn/v1/coding_plan/search")
        self.assertEqual(payload, {"q": "python"})
        self.assertEqual(headers, {"Authorization": "Bearer member-test"})
        self.assertTrue(0 < budget <= 8)
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(
            result["results"][0],
            {
                "url": row["link"],
                "title": "Site",
                "snippet": "text",
                "date": "2026-01-01",
                "provider": "minimax",
            },
        )
        self.assertEqual(result["results"][1]["url"], "https://example.com")

    def test_minimax_http_success_still_requires_provider_success(self):
        self.creds.set_key("minimax", "member-test")
        for status, reason in [
            (1004, "unauthorized"),
            (1002, "rate_limited"),
            (1008, "quota_exceeded"),
            (1010, "upstream_error"),
            (None, "invalid_response"),
            (0, "no_results"),
        ]:
            self.http.post.return_value = {
                "base_resp": {"status_code": status, "status_msg": "member-test"},
                "organic": [],
            }
            result = self.engine.search("q", provider="minimax")
            self.assertFalse(result["ok"])
            self.assertEqual(result["attempts"][0]["error"]["code"], reason)
            self.assertNotIn("member-test", json.dumps(result))
        self.http.post.return_value = {"base_resp": {"status_code": 0}}
        self.assertEqual(
            self.engine.search("q", provider="minimax")["attempts"][0]["error"]["code"],
            "invalid_response",
        )

    def test_cli_configure_minimax_from_stdin(self):
        out = io.StringIO()
        with (
            patch("aip_web_search.cli.load_config", return_value=self.config),
            redirect_stdout(out),
            patch("sys.stdin", io.StringIO("member-test\n")),
        ):
            status = main(["credentials", "set", "minimax", "--stdin", "--json"])
        self.assertEqual(status, 0)
        self.assertNotIn("member-test", out.getvalue())
        self.assertEqual(self.creds.get("minimax").token, "member-test")

    def _agy(self, events, exitcode=0, preamble=""):
        binary = self.config.home / "agy"
        binary.write_text(
            f"#!{sys.executable}\nimport os,sys,json,time\n"
            + preamble
            + f"print({events!r})\nsys.exit({exitcode})\n"
        )
        binary.chmod(0o700)
        self.enterContext(
            patch("aip_web_search.antigravity.shutil.which", return_value=str(binary))
        )

    @staticmethod
    def _events(text, *, tool="search_web", state="DONE", status="SUCCESS"):
        return "\n".join(
            json.dumps(e)
            for e in [
                {"event": "init", "init": {"tools": ["search_web"]}},
                {
                    "event": "step_update",
                    "step_update": {"state": state, "step_type": "tool", "tool_name": tool},
                },
                {
                    "event": "result",
                    "result": {"status": status, "response": text, "usage": {"total_tokens": 500}},
                },
            ]
        )

    def test_google_delegates_in_restricted_ephemeral_workspace(self):
        url = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc_123="
        text = f"Search [Site]({url}), {url}。\n[Other](https://example.org/page_(one))"
        os.environ["GEMINI_API_KEY"] = "unrelated"
        os.environ["AIP_WEB_SEARCH_MINIMAX_API_KEY"] = "another-key"
        self._agy(
            self._events(text),
            preamble="""
assert not os.listdir(".")
assert not any("API_KEY" in k for k in os.environ)
assert "--sandbox" in sys.argv and "--disable-slash-commands" in sys.argv
assert "--no-server" in sys.argv and "--dangerously-skip-permissions" not in sys.argv
assert "stream-json" == sys.argv[sys.argv.index("--output-format")+1]
deny = json.loads(sys.argv[sys.argv.index("--settings")+1])["permissions"]["deny"]
assert {"command(*)","read_file(*)","write_file(*)","mcp(*)"} <= set(deny)
assert {"read_url(*)","execute_url(*)","download_url(*)"} <= set(deny)
assert sys.argv[-2]=="-p" and "--remote-agent" not in sys.argv
""",
        )
        result = self.engine.search('/test "--remote-agent"\n<query>', provider="google", limit=2)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["answer"], text)
        self.assertEqual(result["usage"], {"total_tokens": 500})
        self.assertEqual(
            [r["url"] for r in result["results"]], [url, "https://example.org/page_(one)"]
        )
        self.assertEqual(result["results"][0]["title"], "Site")
        self.assertEqual(result["results"][0]["provider"], "google")
        self.http.post.assert_not_called()

    def test_google_exit_zero_is_insufficient(self):
        for events, expected in [
            ("", "invalid_response"),
            ("malformed", "invalid_response"),
            (self._events("https://example.org", state="ACTIVE"), "search_not_performed"),
            (self._events("https://example.org", tool="run_command"), "unexpected_tool"),
            (self._events("https://example.org", status="ERROR"), "cli_error"),
            (self._events("no links"), "no_results"),
        ]:
            with self.subTest(expected=expected):
                self._agy(events)
                result = self.engine.search("test", provider="google")
                self.assertFalse(result["ok"])
                self.assertEqual(result["attempts"][0]["error"]["code"], expected)

    def test_google_missing_client_rate_limit_and_timeout(self):
        def check(code):
            result = self.engine.search("test", provider="google", timeout=1)
            self.assertFalse(result["ok"])
            self.assertEqual(result["attempts"][0]["error"]["code"], code)
            self.assertNotIn("sensitive detail", json.dumps(result))

        check("missing_dependency")
        self._agy(
            "", exitcode=1, preamble="print('quota exceeded: sensitive detail',file=sys.stderr)\n"
        )
        check("rate_limited")
        self._agy("", preamble="time.sleep(15)\n")
        start = time.monotonic()
        check("timeout")
        self.assertLess(time.monotonic() - start, 5)

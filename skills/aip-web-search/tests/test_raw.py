import io
import json
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from aip_web_search.antigravity import _parse
from aip_web_search.cli import main
from aip_web_search.config import Config
from aip_web_search.credentials import Credential
from aip_web_search.errors import SearchError
from aip_web_search.http import Http
from aip_web_search.results import grok_results


def response(data):
    body = io.BytesIO(json.dumps(data).encode())
    body.headers = Message()
    body.headers["Content-Type"] = "application/json; charset=utf-8"
    body.headers["Set-Cookie"] = "private-cookie"
    body.status = 200
    return body


class RawTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = Config(home=home, directory=home / "config")
        self.enterContext(patch("aip_web_search.cli.load_config", return_value=self.config))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "AIP_WEB_SEARCH_KIMI_API_KEY": "test-member-key",
                    "AIP_WEB_SEARCH_DEEPSEEK_API_KEY": "test-metered-key",
                },
                clear=True,
            )
        )

    def run_cli(self, *args, responses, code=0):
        buf = io.StringIO()
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=responses) as opening,
            redirect_stdout(buf),
        ):
            self.assertEqual(main(list(args)), code)
        self.assertEqual(opening.call_count, len(responses))
        return json.loads(buf.getvalue())

    def test_raw_opt_in_does_not_reissue_or_clip_upstream(self):
        rows = [{"url": "https://example.org/a", "snippet": "x" * 2205, "ranking": {"score": 0.5}}]
        payload = {"search_results": rows * 2 + [{"url": "https://example.org/b"}], "extra": [1, 2]}
        args = ("search", "test", "--limit", "1", "--provider", "kimi")
        normal = self.run_cli(*args, "--json", responses=[response(payload)])
        self.assertNotIn("raw", normal)
        result = self.run_cli(*args, "--raw", responses=[response(payload)])
        self.assertEqual(result["results"], normal["results"])
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(len(result["results"][0]["snippet"]), 2000)
        self.assertTrue(result["results"][0]["snippet_truncated"])
        self.assertEqual(result["available_results"], 2)
        (entry,) = result["raw"]
        self.assertEqual(entry["response"], payload)
        self.assertEqual(entry["request"]["body"], {"text_query": "test"})
        self.assertEqual(entry["status"], 200)
        self.assertNotIn("test-member-key", json.dumps(result))
        self.assertNotIn("private-cookie", json.dumps(result))

    def test_parallel_raw_keeps_rejected_rows_with_provider(self):
        bad = {"search_results": [{"url": "not a url", "text": "detail"}]}
        good = {"results": [{"url": "https://example.org", "text": "second"}]}
        self.config.providers = ("kimi", "deepseek")

        def respond(req, **kwargs):
            return response(bad if req.host == "api.kimi.com" else good)

        output = io.StringIO()
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=respond) as opening,
            redirect_stdout(output),
        ):
            self.assertEqual(main(["search", "test", "--raw"]), 0)
        self.assertEqual(opening.call_count, 2)
        result = json.loads(output.getvalue())
        self.assertEqual(
            {r["provider"]: r["response"] for r in result["raw"]}, {"kimi": bad, "deepseek": good}
        )

    def test_raw_fetch_includes_unclipped_body(self):
        data = {"content": "a" * 500, "meta": {"date": "2025-01-01"}}
        result = self.run_cli(
            "fetch",
            "https://example.org",
            "--provider",
            "deepseek",
            "--max-chars",
            "100",
            "--raw",
            "--json",
            responses=[response(data)],
        )
        self.assertTrue(result["truncated"])
        self.assertEqual(result["raw"][0]["response"], data)

    def test_rejected_http_request_keeps_status_but_no_error_body(self):
        err = urllib.error.HTTPError(
            "https://example.org", 403, "Denied", {}, io.BytesIO(b'{"token":"private-error"}')
        )
        result = self.run_cli(
            "search", "test", "--provider", "kimi", "--raw", responses=[err], code=1
        )
        self.assertNotIn("private-error", json.dumps(result))
        self.assertEqual(result["raw"][0]["status"], 403)
        self.assertNotIn("response", result["raw"][0])

    def test_deepseek_content_is_explicit_and_retains_ranking(self):
        row = {
            "url": "https://example.org",
            "content": "body",
            "site_name": "Example",
            "authority": 0,
            "rerank_score": 2.31,
            "summary": "separate summary",
            "snippet": "short",
        }
        result = self.run_cli(
            "search",
            "x" * 129,
            "--limit",
            "50",
            "--provider",
            "deepseek",
            "--deepseek-content",
            "--raw",
            responses=[response({"results": [row]})],
        )
        source = result["results"][0]
        for key in ("content", "authority", "site_name", "rerank_score", "snippet"):
            self.assertEqual(source[key], row[key])
        record = result["raw"][0]
        self.assertEqual(
            record["request"]["body"], {"query": "x" * 129, "count": 50, "need_content": True}
        )
        self.assertEqual(record["response"]["results"][0]["summary"], "separate summary")
        self.run_cli(
            "search", "x", "--provider", "deepseek", "--limit", "51", "--json", responses=[], code=2
        )
        self.run_cli(
            "search", "x" * 10001, "--provider", "deepseek", "--json", responses=[], code=2
        )
        self.run_cli(
            "search", "x", "--provider", "kimi", "--deepseek-content", responses=[], code=2
        )
        self.run_cli(
            "search", "x", "--provider", "kimi", "--codex-length", "long", responses=[], code=2
        )

    def test_codex_length_and_reference_id(self):
        data = {
            "output": "long excerpts",
            "encrypted_output": "private-opaque",
            "results": [{"url": "https://example.org", "domain": "example.org", "ref_id": "ref-A"}],
        }
        with patch(
            "aip_web_search.credentials.Credentials.get",
            return_value=Credential("test-credential", "fixture", "acct"),
        ):
            result = self.run_cli(
                "search",
                "test",
                "--provider",
                "codex",
                "--codex-length",
                "long",
                "--raw",
                responses=[response(data)],
            )
        record = result["raw"][0]
        self.assertNotIn("private-opaque", json.dumps(result))
        self.assertEqual(record["request"]["body"]["commands"]["response_length"], "long")
        self.assertEqual(result["results"][0]["ref_id"], "ref-A")
        self.assertEqual(result["output"], "long excerpts")

    def test_grok_keeps_opened_and_unsubstantiated_links_separate(self):
        opened = "https://example.org/open"
        only_text = "https://example.org/answer_"
        annotation = "https://example.org/cited"
        data = {
            "output": [
                {
                    "type": "web_search_call",
                    "action": {"sources": [{"url": "https://example.org/first"}]},
                },
                {"type": "web_search_call", "action": {"type": "open_page", "url": opened}},
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": f"[source]({opened}) {only_text}。 {annotation}",
                            "annotations": [
                                {"type": "url_citation", "url": opened, "title": "Article"},
                                {"type": "url_citation", "url": annotation},
                            ],
                        }
                    ],
                },
            ]
        }
        result = grok_results(data, 1, "web_search")
        self.assertEqual(result["available_results"], 3)
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["title"], "Article")
        self.assertEqual(result["opened_urls"], [opened])
        self.assertEqual(
            result["answer_links"],
            [
                {"url": opened, "evidence": ["open_page", "url_citation"]},
                {"url": only_text, "evidence": []},
                {"url": annotation, "evidence": ["url_citation"]},
            ],
        )
        data["output"] = data["output"][2:]
        with self.assertRaises(SearchError):
            grok_results(data, 1, "web_search")

    def test_raw_does_not_include_headers_or_reflected_credentials(self):
        trace = {}
        http = Http()
        headers = {"Authorization": "Bearer my-test-token", "ChatGPT-Account-Id": "test-account"}
        payload = {
            "nested": [
                {
                    "accessToken": "fake-secret",
                    "Cookie": "private-cookie",
                    "text": "my-test-token test-account Bearer abcdefghijk",
                }
            ],
            "usage": {"total_tokens": 123},
        }
        with patch.object(http.opener, "open", return_value=response(payload)):
            http.post("https://example.org", {}, headers, 1, exchange=trace)
        for v in ("test-account", "my-test-token", "fake-secret", "private-cookie", "abcdefghijk"):
            self.assertNotIn(v, json.dumps(trace))
        self.assertEqual(trace["response"]["usage"], {"total_tokens": 123})

    def test_agy_retains_web_step_and_full_result_but_not_local_context(self):
        events = [
            {"event": "init", "config": "private"},
            {"event": "step_update", "step_update": {"step_type": "other", "text": "private"}},
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "tool_name": "search_web",
                    "state": "DONE",
                    "input": "query",
                },
            },
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "x" * 13000,
                    "usage": {"total_tokens": 100},
                    "session_id": "private",
                },
            },
        ]
        trace = {"search_web": []}
        _parse("\n".join(map(json.dumps, events)), "private", 0, trace)
        self.assertEqual(len(trace["search_web"]), 1)
        self.assertEqual(trace["response"]["usage"]["total_tokens"], 100)
        self.assertEqual(len(trace["response"]["response"]), 13000)
        self.assertNotIn("private", json.dumps(trace))

"""Exercise the installed CLI contract with fake HTTP and an isolated agy process."""

import io
import json
import os
import shlex
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from aip_web_search import stats
from aip_web_search.cli import main
from aip_web_search.config import Config
from aip_web_search.credentials import Credential, Credentials

URL = "https://example.org/info?a=1&a=2#section"


def http_response(data, mime="application/json"):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    body = io.BytesIO(raw)
    body.headers = Message()
    body.headers["Content-Type"] = mime
    body.headers["Set-Cookie"] = "private-header"
    body.status = 200
    return body


def denied(status):
    return urllib.error.HTTPError(URL, status, "Denied", {}, io.BytesIO(b"private-diagnostic"))


class DirectTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = Config(home=home, directory=home / "config")
        self.enterContext(patch("aip_web_search.cli.load_config", return_value=self.config))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(home),
                    "PATH": str(home),
                    "AIP_WEB_SEARCH_KIMI_API_KEY": "private-member",
                    "AIP_WEB_SEARCH_DEEPSEEK_API_KEY": "private-metered",
                    "AIP_WEB_SEARCH_MINIMAX_API_KEY": "private-plan",
                },
                clear=True,
            )
        )
        self.opening = self.enterContext(patch("urllib.request.OpenerDirector.open"))
        self.opening.side_effect = AssertionError("unexpected network access")

    def cli(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(list(args)), code, out.getvalue())
        self.assertNotIn("private-", out.getvalue())
        return json.loads(out.getvalue())

    def test_catalog_help_and_every_example_are_offline(self):
        with (
            patch("aip_web_search.native_auth.NativeAuth.refresh") as refresh,
            patch("subprocess.Popen") as launch,
            redirect_stdout(io.StringIO()) as text,
        ):
            self.assertEqual(main([]), 0)
            catalog = self.cli("catalog", "--json")
            self.assertFalse(catalog["network_checked"])
            self.assertEqual(len(catalog["operations"]), 11)
            self.assertNotIn("private-", text.getvalue())
            with patch.object(Credentials, "get", side_effect=AssertionError("auth")):
                for row in catalog["operations"]:
                    name = [row["provider"], row["operation"]]
                    self.assertIn(" ".join(name), text.getvalue())
                    with self.subTest(name=name), redirect_stdout(io.StringIO()) as help_text:
                        with self.assertRaises(SystemExit) as ctx:
                            main([*name, "--help"])
                        self.assertEqual(ctx.exception.code, 0)
                        self.assertIn(row["example"], help_text.getvalue())
                        args = shlex.split(row["example"])[1:]
                        result = self.cli(*args, "--dry-run")
                        self.assertTrue(result["meta"]["dry_run"])
                        self.assertNotIn("response", result)
            launch.assert_not_called()
            refresh.assert_not_called()
        self.opening.assert_not_called()
        self.assertFalse(self.config.directory.exists())

    def test_only_supplied_parameters_are_sent(self):
        for args, expected in (
            (["deepseek", "search", "abc"], {"query": "abc"}),
            (["kimi", "search", "abc"], {"text_query": "abc"}),
            (
                ["kimi", "search", "abc", "--search-mode", "links"],
                {"text_query": "abc", "search_mode": "links"},
            ),
            (["minimax", "search", "abc"], {"q": "abc"}),
            (["deepseek", "fetch", URL], {"url": URL}),
            (["kimi", "fetch", URL], {"url": URL}),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args, "--dry-run")["meta"]["request"], expected)

    def test_deepseek_preserves_all_fields_order_and_repeated_urls(self):
        args = [
            "deepseek",
            "search",
            " 话题 ",
            "--count",
            "1",
            "--need-content",
            "--ori-question",
            "原问题",
        ]
        preview = self.cli(*args, "--dry-run")
        body = {"query": " 话题 ", "count": 1, "need_content": True, "ori_question": "原问题"}
        self.assertEqual(preview["meta"]["request"], body)
        row = {
            "url": URL,
            "snippet": "a" * 2300,
            "summary": "摘要",
            "content": "",
            "extra": [0, None, {"future": True}],
        }
        data = {"results": [row, dict(row, snippet="另一处"), row, {}, None], "new": "next"}
        self.opening.side_effect = [http_response(data)]
        result = self.cli(*args)
        self.opening.assert_called_once()
        request = self.opening.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.deepseek.com/v1/tools/search")
        self.assertEqual(json.loads(request.data), body)
        self.assertEqual(result["meta"]["request"], body)
        self.assertEqual(result["response"], data)
        self.assertEqual(set(result), {"meta", "response"})
        totals = stats.summary(self.config)["totals"]
        self.assertEqual([(r["provider"], r["calls"]) for r in totals], [("deepseek", 1)])

    def test_missing_empty_unknown_and_fewer_rows_are_distinct(self):
        for payload in (
            {},
            {"results": None},
            {"results": []},
            {"results": [{"url": URL}]},
            [{"results_v2": [1, 2]}],
            None,
        ):
            with self.subTest(payload=payload):
                self.opening.side_effect = [http_response(payload)]
                result = self.cli("deepseek", "search", "q", "--count", "10")
                self.assertEqual(result["response"], payload)

    def test_invalid_arguments_never_resolve_credentials(self):
        with patch.object(Credentials, "get", side_effect=AssertionError("auth")):
            for args in (
                ["deepseek", "search", "q", "--count", "51"],
                ["deepseek", "search", " "],
                ["codex", "open", "https://user@example.org/"],
                ["codex", "find", "http://localhost/", "x"],
                ["codex", "find", URL, " "],
                ["kimi", "fetch", "http://10.0.0.3/"],
                ["grok", "web_search", "x", "--timeout", "nan"],
                ["codex", "search_query", "x", "--domain", " "],
            ):
                with self.subTest(args=args):
                    self.assertIn("error", self.cli(*args, code=2))
            with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as ctx:
                main(["kimi", "search", "x", "--count", "10"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("kimi search", err.getvalue())
            self.assertIn("--count", err.getvalue())
        self.opening.assert_not_called()
        self.assertFalse(self.config.directory.exists())

    def test_missing_credentials_never_uses_another_configured_provider(self):
        del os.environ["AIP_WEB_SEARCH_KIMI_API_KEY"]
        result = self.cli("kimi", "search", "test", code=1)
        self.assertEqual(result["error"]["code"], "missing_credentials")
        self.assertNotIn("response", result)
        self.opening.assert_not_called()

    def test_markdown_and_access_notice_survive_without_fallback(self):
        texts = ["# 文章\n" + "文" * 25000 + "末尾\r\n", "# Just a moment...", ""]
        self.opening.side_effect = [http_response(t.encode(), "text/markdown") for t in texts]
        for text in texts:
            result = self.cli("kimi", "fetch", URL)
            self.assertEqual(result["response"], text)
            self.assertEqual(result["meta"]["http_status"], 200)
            self.assertNotIn("ok", result)
            self.assertNotIn("truncated", result)
            self.assertEqual(self.opening.call_args.args[0].get_header("Accept"), "text/markdown")
        self.assertEqual(self.opening.call_count, len(texts))

    def test_codex_commands_and_inaccessible_output(self):
        args = [
            "codex",
            "search_query",
            "q",
            "--domain",
            "a.example.org",
            "--domain",
            "b.example.org",
            "--recency",
            "7",
            "--response-length",
            "short",
            "--dry-run",
        ]
        request = self.cli(*args)["meta"]["request"]
        self.assertEqual(
            request["commands"],
            {
                "search_query": [
                    {"q": "q", "domains": ["a.example.org", "b.example.org"], "recency": 7}
                ],
                "response_length": "short",
            },
        )
        req = self.cli("codex", "find", URL, "needle", "--dry-run")["meta"]["request"]
        self.assertEqual(req["commands"], {"find": [{"ref_id": URL, "pattern": "needle"}]})
        data = {"results": [], "output": "Internal Error () URL is not accessible via this tool."}
        self.opening.side_effect = [http_response(data)]
        with patch.object(Credentials, "get", return_value=Credential("key", "test", "account")):
            result = self.cli("codex", "open", URL, "--lineno", "600")
        self.assertEqual(
            result["meta"]["request"]["commands"],
            {
                "open": [{"ref_id": URL, "lineno": 600}],
            },
        )
        self.assertEqual(result["response"], data)
        self.assertNotIn("ok", result)

    def test_grok_keeps_message_and_tool_evidence_separate(self):
        data = {
            "output": [
                {"type": "message", "content": [{"text": URL}]},
                {"type": "web_search_call", "action": {"sources": []}},
            ],
            "usage": {"total_tokens": 50},
        }
        self.opening.side_effect = [http_response(data)]
        with patch.object(Credentials, "get", return_value=Credential("private-login", "test")):
            result = self.cli("grok", "x_search", "按原话查询", "--max-output-tokens", "800")
        body = json.loads(self.opening.call_args.args[0].data)
        self.assertEqual(body["input"], "按原话查询")
        self.assertEqual(body["tools"], [{"type": "x_search"}])
        self.assertEqual(body["max_output_tokens"], 800)
        self.assertEqual(result["response"], data)

    def test_business_error_retains_status_and_redacts_secrets(self):
        payload = {
            "base_resp": {"status_code": 1008, "status_msg": "private-plan"},
            "debug": [{"authorization": "private-raw", "sessionId": "private-id"}],
        }
        self.opening.side_effect = [http_response(payload)]
        result = self.cli("minimax", "search", "test", code=1)
        self.assertEqual(result["meta"]["http_status"], 200)
        self.assertEqual(result["error"]["code"], "quota_exceeded")
        self.assertEqual(result["response"]["base_resp"]["status_code"], 1008)
        self.assertEqual(result["meta"]["redacted"], ["response"])

    def test_auth_retry_stays_on_same_provider_and_counts_one_call(self):
        self.opening.side_effect = [denied(401), http_response({"encrypted_output": "private-x"})]
        with patch.object(
            Credentials, "get", return_value=Credential("private-key", "test", "id1")
        ):
            result = self.cli("codex", "open", URL)
        reqs = [call.args[0] for call in self.opening.call_args_list]
        self.assertEqual([req.host for req in reqs], ["chatgpt.com", "chatgpt.com"])
        self.assertEqual(reqs[0].data, reqs[1].data)
        self.assertEqual(result["meta"]["http_attempts"], [401, 200])
        self.assertEqual(result["response"]["encrypted_output"], "[REDACTED]")
        self.assertEqual(stats.summary(self.config)["totals"][0]["calls"], 1)

    def test_http_failures_do_not_invent_a_partial_result_or_switch_provider(self):
        short = http_response(b"short", "text/markdown")
        short.headers["Content-Length"] = "300"
        for response, code in (
            (short, "incomplete_response"),
            (denied(403), "forbidden"),
            (TimeoutError(), "timeout"),
            (http_response(b"{"), "invalid_response"),
            (http_response(b"\xff", "text/plain"), "invalid_response"),
            (http_response(b"a" * (8 * 1024 * 1024 + 1), "text/plain"), "response_too_large"),
        ):
            self.opening.reset_mock()
            self.opening.side_effect = [response]
            result = self.cli("kimi", "fetch", URL, code=1)
            self.opening.assert_called_once()
            self.assertEqual(result["error"]["code"], code)
            self.assertNotIn("response", result)
            if code != "timeout":
                self.assertTrue(result["meta"]["response_omitted"])

    def test_agy_selected_events_and_result_survive_without_links(self):
        step = {
            "step_type": "tool",
            "state": "DONE",
            "tool_name": "search_web",
            "output": "evidence",
            "args": {"token": "private-secret"},
            "internal": "private-note",
        }
        events = [
            {"event": "init", "context": "private-context"},
            {"event": "step_update", "step_update": step},
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "无链接",
                    "session_id": "private-session",
                },
            },
        ]
        script = self.config.home / "agy"
        args = ["agy", "search_web", "my query"]
        preview = self.cli(*args, "--dry-run")["meta"]["request"]["argv"]
        script.write_text(
            f"#!{sys.executable}\nimport sys\nassert sys.argv[1:] == {preview[1:]!r}\n"
            + "".join(f"print({json.dumps(event)!r})\n" for event in events)
        )
        script.chmod(0o700)
        result = self.cli(*args)
        self.assertEqual(result["meta"]["exit_code"], 0)
        self.assertEqual(result["meta"]["redacted"], ["response"])
        self.assertEqual(result["response"]["result"]["response"], "无链接")
        self.assertEqual(result["response"]["search_web"][0]["output"], "evidence")
        self.opening.assert_not_called()

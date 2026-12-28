import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from aip_web_search import stats
from aip_web_search.cli import main
from aip_web_search.config import PROVIDERS, Config, load_config
from aip_web_search.engine import SearchEngine
from aip_web_search.errors import SearchError


class ParallelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = Config(home=root, directory=root / "config")
        self.creds = Mock()
        self.creds.describe.return_value = {"state": "configured"}
        self.sources = Mock()
        self.engine = SearchEngine(self.config, credentials=self.creds, providers=self.sources)
        self.enterContext(patch("aip_web_search.cli.load_config", return_value=self.config))

    def test_web_first_round_fans_out_and_keeps_provider_details(self):
        barrier = Barrier(len(PROVIDERS), timeout=4)

        def run(name, query, **options):
            # Every provider must start before even the fastest one can finish.
            barrier.wait()
            self.assertEqual(query, "paper" if name == "codex" else "中文")
            self.assertEqual(options["deepseek_content"], name == "deepseek")
            self.assertEqual(options["codex_length"], "long" if name == "codex" else None)
            if name == "minimax":
                raise SearchError("rate_limited", "private-error")
            data = {
                "results": [{"url": f"https://example.org/path#{name}", "provider": name}],
                "available_results": 2,
            }
            if name == "codex":
                data["output"] = "paper excerpts"
            if name in ("grok", "google"):
                data.update(answer=name, usage={"sample": 3})
            return data

        self.sources.search.side_effect = run
        with (
            patch("aip_web_search.cli.SearchEngine", return_value=self.engine),
            redirect_stdout(io.StringIO()) as buf,
        ):
            code = main(
                [
                    "search",
                    "中文",
                    "--query-for",
                    "codex",
                    "paper",
                    "--json",
                    "--codex-length",
                    "long",
                    "--deepseek-content",
                ]
            )
        result = json.loads(buf.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(self.sources.search.call_count, 6)
        self.assertEqual(result["provider"], "multiple")
        self.assertEqual(result["distinct_urls"], 1)
        self.assertEqual(result["available_results"], 10)
        self.assertEqual(
            [r["provider"] for r in result["results"]],
            [name for name in PROVIDERS if name != "minimax"],
        )
        self.assertEqual(result["details"]["codex"]["output"], "paper excerpts")
        self.assertEqual(result["details"]["grok"]["answer"], "grok")
        self.assertEqual(result["details"]["google"]["usage"], {"sample": 3})
        self.assertEqual(len(result["attempts"]), 6)
        self.assertEqual(
            next(a for a in result["attempts"] if not a["ok"])["error"]["code"], "rate_limited"
        )

    def test_unavailable_accounts_are_skipped_without_network_or_stats(self):
        self.creds.describe.return_value = {"state": "unavailable"}
        result = self.engine.search("example")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "no_providers")
        self.assertEqual(result["skipped"], list(PROVIDERS))
        self.sources.search.assert_not_called()
        self.assertEqual(stats.summary(self.config)["totals"], [])
        self.assertFalse(self.config.directory.exists())

    def test_failed_sources_are_counted_even_when_all_fail(self):
        self.config.providers = ("kimi", "codex")

        def run(name, *args, **kwargs):
            if name == "kimi":
                raise SearchError("rate_limited", "quota")
            return {"results": []}  # Incomplete response from an adapter.

        self.sources.search.side_effect = run
        result = self.engine.search("q")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "all_providers_failed")
        self.assertEqual(
            [a["error"]["code"] for a in result["attempts"]], ["rate_limited", "provider_error"]
        )
        rows = stats.summary(self.config)["totals"]
        self.assertEqual([(r["calls"], r["successes"]) for r in rows], [(1, 0), (1, 0)])

    def test_existing_allow_list_and_invalid_queries(self):
        file = self.config.home / "local.toml"
        for option in ("providers", "fallback"):
            file.write_text(f'{option} = ["grok","kimi","grok"]')
            self.assertEqual(load_config(file).providers, ("grok", "kimi"))
        for args in (
            {"provider": "codex", "query_for": [("codex", "more")]},
            {"query_for": [("kimi", "q"), ("kimi", "q")]},
            {"query_for": [("google", "q")], "allow_google": False},
            {"query_for": [("other", "q")]},
            {"query_for": [("kimi", " ")]},
        ):
            with self.subTest(args=args), self.assertRaises(SearchError):
                self.engine.search("q", **args)
        self.sources.search.assert_not_called()

    def test_statistics_are_cumulative_and_private(self):
        self.sources.search.side_effect = [
            {"results": [{"url": "https://example.org/private-url"}], "available_results": 4},
            SearchError("network_error", "private-error"),
        ]
        for _ in range(2):
            self.engine.search("secret-query", provider="kimi")
        self.sources.fetch.return_value = {"content": "private-text"}
        self.engine.fetch("https://example.org/private-url", provider="kimi")
        with redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(main(["stats", "--json"]), 0)
        fetch, search = json.loads(buf.getvalue())["totals"]
        self.assertEqual(fetch["operation"], "fetch")
        self.assertEqual(search["calls"], 2)
        self.assertEqual(search["success_pct"], 50)
        self.assertEqual(search["returned"], 1)
        self.assertEqual(search["available_results"], 4)
        path = self.config.directory / "stats.sqlite3"
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        for secret in (b"secret-query", b"private-url", b"private-error", b"private-text"):
            self.assertNotIn(secret, path.read_bytes())

    def test_stats_update_uses_atomic_counts(self):
        entry = {
            "provider": "grok",
            "ok": True,
            "elapsed_ms": 10,
            "returned": 3,
            "available_results": 5,
        }
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertTrue(
                all(pool.map(lambda _: stats.record(self.config, "x_search", [entry]), range(24)))
            )
        (row,) = stats.summary(self.config)["totals"]
        self.assertEqual((row["calls"], row["returned"], row["avg_ms"]), (24, 72, 10.0))

    def test_stat_errors_do_not_lose_a_good_result(self):
        self.config.directory.touch()
        self.sources.search.return_value = {"results": [], "available_results": 0}
        result = self.engine.search("q", provider="kimi")
        self.assertTrue(result["ok"])
        self.assertIn("stats_warning", result)
        self.assertEqual(self.sources.search.call_count, 1)

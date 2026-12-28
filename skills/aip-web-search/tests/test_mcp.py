import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from aip_web_search.errors import SearchError

HAS_MCP = importlib.util.find_spec("mcp") is not None


@unittest.skipUnless(HAS_MCP, "Install the mcp extra to test the MCP adapter")
class McpTests(unittest.TestCase):
    def setUp(self):
        from starlette.testclient import TestClient

        from aip_web_search.mcp_server import BearerGuard, create_server

        self.calls = []
        owner = self

        class Engine:
            def search(self, query, **kwargs):
                owner.calls.append(("search", query, kwargs))
                return {"ok": True, "provider": kwargs["provider"], "results": []}

            def fetch(self, url, **kwargs):
                owner.calls.append(("fetch", url, kwargs))
                raise SearchError("invalid_url", "只接受公网网页")

        self.token = "a" * 48
        server = create_server(Engine())
        self.client = self.enterContext(
            TestClient(BearerGuard(server.streamable_http_app(), self.token))
        )
        self.headers = {
            "authorization": f"Bearer {self.token}",
            "accept": "application/json, text/event-stream",
            "host": "127.0.0.1:9019",
        }

    def rpc(self, method, params=None, headers=None):
        return self.client.post(
            "/mcp",
            headers=self.headers if headers is None else headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        )

    def test_rejects_missing_or_wrong_bearer_before_tool_execution(self):
        for value in ("", "Bearer wrong"):
            headers = {**self.headers, "authorization": value}
            self.assertEqual(self.rpc("tools/list", headers=headers).status_code, 401)
        self.assertEqual(self.calls, [])

    def test_initialization_and_tool_discovery_expose_only_search_and_fetch(self):
        response = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        self.assertEqual(response.json()["result"]["serverInfo"]["name"], "aip-web-search")
        tools = self.rpc("tools/list").json()["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {"aip_web_search", "aip_web_fetch"})

    def test_provider_schemas_separate_local_agent_and_fetch(self):
        import asyncio

        from aip_web_search.mcp_server import create_server

        remote = self.rpc("tools/list").json()["result"]["tools"]
        local = asyncio.run(create_server(object(), local_stdio=True).list_tools())
        for tool in remote:
            self.assertNotIn("raw", tool["inputSchema"]["properties"])
        for tool in local:
            self.assertNotIn("raw", tool.inputSchema["properties"])
        schemas = {t["name"]: t["inputSchema"]["properties"]["provider"]["enum"] for t in remote}
        self.assertIn("minimax", schemas["aip_web_search"])
        self.assertNotIn("google", schemas["aip_web_search"])
        self.assertEqual(schemas["aip_web_fetch"], ["auto", "kimi", "deepseek", "codex"])
        self.assertIn(
            "google",
            next(t for t in local if t.name == "aip_web_search").inputSchema["properties"][
                "provider"
            ]["enum"],
        )
        result = self.rpc(
            "tools/call",
            {"name": "aip_web_search", "arguments": {"query": "q", "provider": "google"}},
        )
        self.assertTrue(result.json()["result"]["isError"])
        self.assertEqual(self.calls, [])

    def test_call_preserves_provider_and_structured_result(self):
        result = self.rpc(
            "tools/call",
            {"name": "aip_web_search", "arguments": {"query": "Python", "provider": "codex"}},
        ).json()["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["provider"], "codex")
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        self.assertEqual(
            self.calls,
            [
                (
                    "search",
                    "Python",
                    {"provider": "codex", "kind": "web", "limit": 5, "allow_google": False},
                )
            ],
        )

    def test_invalid_provider_limit_and_unknown_tool_never_reach_engine(self):
        for arguments in ({"query": "x", "provider": "other"}, {"query": "x", "limit": 100}):
            result = self.rpc("tools/call", {"name": "aip_web_search", "arguments": arguments})
            self.assertTrue(result.json()["result"]["isError"])
        result = self.rpc("tools/call", {"name": "credentials", "arguments": {}})
        self.assertTrue(result.json()["result"]["isError"])
        self.assertEqual(self.calls, [])

    def test_engine_failures_are_mcp_errors_with_original_code(self):
        result = self.rpc(
            "tools/call", {"name": "aip_web_fetch", "arguments": {"url": "http://localhost"}}
        ).json()["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "invalid_url")

    def test_rebinding_and_browser_origins_are_rejected(self):
        headers = {**self.headers, "host": "attacker.example"}
        self.assertEqual(self.rpc("tools/list", headers=headers).status_code, 421)
        headers = {**self.headers, "origin": "https://attacker.example"}
        self.assertEqual(self.rpc("tools/list", headers=headers).status_code, 403)

    def test_token_requires_private_file_permissions(self):
        from aip_web_search.mcp_server import read_token

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "token"
            path.write_text(self.token)
            path.chmod(0o644)
            with self.assertRaises(SearchError):
                read_token(path)
            path.chmod(0o600)
            self.assertEqual(read_token(path), self.token)


if __name__ == "__main__":
    unittest.main()

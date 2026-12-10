import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import socketserver
import sys
from threading import Thread
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from cliproxy_efforts import picker_routes


class _LocalHTTPServer(HTTPServer):
    def server_bind(self):
        # Skip HTTPServer.server_bind()'s socket.getfqdn() lookup, which can
        # stall on loopback-only test runners with unresolvable hostnames.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class GatewayEffortTests(unittest.TestCase):
    def test_reads_exact_gateway_ids_once_without_changing_declared_or_other_routes(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                rows = []
                for model, levels in (("pro", ["high", "max"]), ("other/pro", ["low"]),
                                      ("fixed", []), ("vendor/pro", ["high"])):
                    variants = {level: {"reasoningEffort": level} for level in levels}
                    rows.append({"id": model, "metadata": {"muse-code": {"variants": variants}}})
                rows.extend([
                    {"id": "plain", "metadata": {"muse-code": {"reasoning": False}}},
                    {"id": "broken", "metadata": {"muse-code": {"variants": {"bad": {}}}}},
                ])
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"data": rows}).encode())

            def log_message(self, *args):
                pass

        with _LocalHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = Thread(target=server.handle_request, daemon=True)
            worker.start()
            base = f"http://127.0.0.1:{server.server_port}/gateway/v1"
            settings = {"env": {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_AUTH_TOKEN": "test-token"}}
            routes = {"pro": {}, "other/pro": {"effort_levels": ["medium"]}, "fixed": {}, "plain": {},
                      "broken": {"default_effort": "high"}, "missing": {}, "vendor/pro": {"provider": "another"}}
            metadata = {"models": routes, "effort_catalog": "cliproxyapi"}
            with patch.dict("os.environ", {}, clear=True):
                actual = picker_routes(metadata, settings, {})
            worker.join(timeout=2)
        self.assertEqual(requests, [("/gateway/muse-code/models", "Bearer test-token")])
        self.assertEqual(actual["pro"]["effort_levels"], ["high", "max"])
        self.assertEqual(actual["fixed"]["effort_levels"], [])
        self.assertEqual(actual["plain"]["effort_levels"], [])
        self.assertEqual(actual["broken"], {"default_effort": "high"})
        self.assertEqual(actual["other/pro"], {"effort_levels": ["medium"]})
        self.assertEqual(actual["missing"], {})
        self.assertEqual(actual["vendor/pro"], {"provider": "another"})
        self.assertEqual(routes["pro"], {})

    def test_discovery_is_optional_and_offline_routes_still_open(self):
        routes = {"pro": {"default_effort": "high"}}
        metadata = {"models": routes}
        settings = {"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1"}}
        with patch("cliproxy_efforts.HTTPConnection", side_effect=ConnectionRefusedError) as connect:
            self.assertIs(picker_routes(metadata, settings, {}), routes)
            connect.assert_not_called()
            metadata["effort_catalog"] = "cliproxyapi"
            self.assertIs(picker_routes(metadata, settings, {"env": {"ANTHROPIC_BASE_URL": "https://elsewhere.test"}}), routes)
            connect.assert_not_called()
            self.assertEqual(picker_routes(metadata, settings, {}), routes)
            connect.assert_called_once()

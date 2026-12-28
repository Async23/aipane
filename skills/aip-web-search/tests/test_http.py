import io
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from aip_web_search.errors import SearchError
from aip_web_search.http import Http


class HttpTests(unittest.TestCase):
    def test_error_redacts_bearer_and_does_not_leak_raw_headers(self):
        token = "private-test-key-that-must-not-appear"
        error = urllib.error.HTTPError(
            "https://api.example.com",
            401,
            "Unauthorized",
            {},
            io.BytesIO(json_error(token).encode()),
        )
        http = Http()
        with (
            patch.object(http.opener, "open", side_effect=error),
            self.assertRaises(SearchError) as ctx,
        ):
            http.post("https://api.example.com", {}, {"Authorization": "Bearer " + token}, 1)
        self.assertNotIn(token, str(ctx.exception.to_dict()))
        self.assertIn("[REDACTED]", ctx.exception.message)

    def test_authenticated_request_does_not_follow_redirects(self):
        received = []

        class Destination(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

            do_POST = do_GET

            def log_message(self, *args):
                pass

        destination = ThreadingHTTPServer(("127.0.0.1", 0), Destination)

        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{destination.server_port}/")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        origin = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threads = []
        try:
            for server in (destination, origin):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                threads.append(thread)
            with self.assertRaises(SearchError) as context:
                Http().post(
                    f"http://127.0.0.1:{origin.server_port}/",
                    {},
                    {"Authorization": "Bearer private-test-key"},
                    2,
                )
            self.assertEqual(context.exception.status, 302)
            self.assertEqual(received, [])
        finally:
            for server in (origin, destination):
                server.shutdown()
                server.server_close()
            for thread in threads:
                thread.join(2)


def json_error(token):
    return '{"error":"rejected ' + token + '"}'


if __name__ == "__main__":
    unittest.main()

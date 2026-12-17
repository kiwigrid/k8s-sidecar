"""
Unit tests for token authentication on requests to REQ_URL (#321).

The token is read from REQ_TOKEN_FILE for every request and sent in the header
REQ_TOKEN_HEADER. It must never reach another host, a *.url download or the log.

Only the standard library is used, so these run with `python -m unittest
discover -s test/unit` and need no cluster and no extra test dependency.
"""
import base64
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.argv = [sys.argv[0]]  # helpers.py parses sys.argv with argparse at import time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

import helpers   # noqa: E402
import resources  # noqa: E402

_TOKEN = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJzaWRlY2FyIn0.c2lnbmF0dXJl"


class _Handler(BaseHTTPRequestHandler):
    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.seen.append(self.headers)
        location = self.server.redirects.get(self.path)
        self.send_response(302 if location else 200)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_GET = do_POST = _answer

    def log_message(self, *args):
        pass


class ReqTokenTest(unittest.TestCase):
    def setUp(self):
        # Start without any authentication settings from the outside
        env = {key: value for key, value in os.environ.items() if not key.startswith(("REQ_", "URL_"))}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.token_file = os.path.join(directory.name, "token")
        self._write_token(_TOKEN)
        os.environ["REQ_TOKEN_FILE"] = self.token_file

        self.server, self.url = self._start_server()

    def _start_server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.seen, server.redirects = [], {}
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}"

    def _write_token(self, token):
        with open(self.token_file, "w") as file:
            file.write(token)

    def _header(self, name, server=None):
        return [headers.get(name) for headers in (server or self.server).seen]

    def test_token_is_sent_as_bearer_token_by_default(self):
        for method in ("GET", "POST"):
            with self.subTest(method):
                self.server.seen.clear()
                helpers.request(self.url, method)
                self.assertEqual([f"Bearer {_TOKEN}"], self._header("Authorization"))

    def test_authorization_header_is_recognized_in_any_letter_case(self):
        os.environ["REQ_TOKEN_HEADER"] = "authorization"
        helpers.request(self.url, "GET")
        self.assertEqual([f"Bearer {_TOKEN}"], self._header("Authorization"))

    def test_custom_header_contains_only_the_token(self):
        os.environ["REQ_TOKEN_HEADER"] = "X-JWT-Assertion"
        helpers.request(self.url, "GET")
        self.assertEqual([_TOKEN], self._header("X-JWT-Assertion"))
        self.assertEqual([None], self._header("Authorization"))

    def test_rotated_token_is_used_for_the_next_request(self):
        helpers.request(self.url, "GET")
        self._write_token("rotated\n")
        helpers.request(self.url, "GET")
        self.assertEqual([f"Bearer {_TOKEN}", "Bearer rotated"], self._header("Authorization"))

    def test_token_replaces_basic_auth(self):
        os.environ.update(REQ_USERNAME="user", REQ_PASSWORD="pass", REQ_TOKEN_HEADER="X-JWT-Assertion")
        helpers.request(self.url, "GET")
        self.assertEqual([_TOKEN], self._header("X-JWT-Assertion"))
        self.assertEqual([None], self._header("Authorization"))

    def test_token_is_not_sent_with_url_downloads(self):
        """Everybody who can create a ConfigMap could steal the token otherwise."""
        os.environ.update(REQ_USERNAME="user", REQ_PASSWORD="pass")
        for header in ("Authorization", "X-JWT-Assertion"):
            with self.subTest(header):
                self.server.seen.clear()
                os.environ["REQ_TOKEN_HEADER"] = header
                resources._get_file_data_and_name("a.url", self.url, False)
                basic_auth = "Basic " + base64.b64encode(b"user:pass").decode()
                self.assertEqual([basic_auth], self._header("Authorization"))
                self.assertEqual([None], self._header("X-JWT-Assertion"))

    def test_token_is_not_sent_to_another_host_after_a_redirect(self):
        other, other_url = self._start_server()
        self.server.redirects["/"] = other_url
        for header in ("Authorization", "X-JWT-Assertion"):
            with self.subTest(header):
                other.seen.clear()
                os.environ["REQ_TOKEN_HEADER"] = header
                helpers.request(self.url, "GET")
                self.assertEqual([None], self._header(header, other))

    def test_token_is_kept_after_a_redirect_on_the_same_host(self):
        os.environ["REQ_TOKEN_HEADER"] = "X-JWT-Assertion"
        self.server.redirects["/"] = "/new"
        helpers.request(self.url, "GET")
        self.assertEqual([_TOKEN, _TOKEN], self._header("X-JWT-Assertion"))

    def test_unusable_token_sends_no_request_and_is_not_logged(self):
        """There is no fallback to basic auth or to a request without authentication."""
        os.environ.update(REQ_USERNAME="user", REQ_PASSWORD="pass")
        for reason, token in {
            "empty": " \n",
            "line break": "s3cret\ns3cret",
            "space": "Bearer s3cret",
            "not ASCII": "s3cret€",
        }.items():
            with self.subTest(reason), self.assertLogs("k8s-sidecar", level="DEBUG") as logs:
                self._write_token(token)
                self.assertEqual("", helpers.request(self.url, "GET").text)
                self.assertEqual([], self.server.seen)
                self.assertIn("ERROR", [record.levelname for record in logs.records])
                self.assertNotIn("s3cret", "\n".join(logs.output))

    def test_missing_token_file_sends_no_request(self):
        os.remove(self.token_file)
        with self.assertLogs("k8s-sidecar", level="ERROR") as logs:
            self.assertEqual("", helpers.request(self.url, "GET").text)
        self.assertEqual([], self.server.seen)
        self.assertIn("REQ_TOKEN_FILE", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()

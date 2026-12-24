"""
Unit tests for *.url downloads that fail after the file was written before.

Only the standard library is used, so these run with `python -m unittest
discover -s test/unit` and need no cluster and no extra test dependency.
"""
import base64
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest import mock

sys.argv = [sys.argv[0]]  # helpers.py parses sys.argv with argparse at import time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

import helpers   # noqa: E402
import resources  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(self.server.status)
        self.end_headers()
        self.wfile.write(self.server.body)

    def log_message(self, *args):
        pass


class UrlDownloadFailureTest(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.server.status, self.server.body = 200, b"dashboard"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/"

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name

        retries = mock.patch.multiple(helpers, REQ_RETRY_TOTAL=0, REQ_RETRY_CONNECT=0)
        retries.start()
        self.addCleanup(retries.stop)

    def _update(self, content_type=helpers.CONTENT_TYPE_TEXT, key="dash.json.url", content=None):
        url = self.url if content is None else content
        if content_type == helpers.CONTENT_TYPE_BASE64_BINARY:
            url = base64.b64encode(url.encode()).decode()
        metadata = SimpleNamespace(namespace="default", name="dashboards")
        return resources._update_file(key, url, self.folder, metadata,
                                      resources.RESOURCE_CONFIGMAP, False, content_type, False)

    def _read(self):
        with open(os.path.join(self.folder, "dash.json"), "rb") as f:
            return f.read()

    def test_failed_download_keeps_the_existing_file(self):
        for content_type in (helpers.CONTENT_TYPE_TEXT, helpers.CONTENT_TYPE_BASE64_BINARY):
            for status in (404, 503):
                with self.subTest(content_type=content_type, status=status):
                    self.server.status, self.server.body = 200, f"dashboard {content_type} {status}".encode()
                    self.assertTrue(self._update(content_type))
                    self.server.status = status
                    self.assertFalse(self._update(content_type))
                    self.assertEqual(self.server.body, self._read())

    def test_first_download_that_fails_still_creates_an_empty_file(self):
        self.server.status = 404
        self.assertTrue(self._update())
        self.assertEqual(b"", self._read())

    def test_plain_key_with_an_empty_value_empties_its_file(self):
        self.assertTrue(self._update(key="dash.json", content="dashboard"))
        self.assertTrue(self._update(key="dash.json", content=""))
        self.assertEqual(b"", self._read())


if __name__ == "__main__":
    unittest.main()

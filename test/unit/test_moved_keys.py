"""
Unit tests for updates that move a file from one key to another.

"data" and "binaryData" keys, and "name" and "name.url" keys, all end up as the
file "name", so dropping the old key must not remove a file that is still provided.

Only the standard library is used, so these run with `python -m unittest
discover -s test/unit` and need no cluster and no extra test dependency.
"""
import base64
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.argv = [sys.argv[0]]  # helpers.py parses sys.argv with argparse at import time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

import resources  # noqa: E402


def _b64(text):
    return base64.b64encode(text.encode()).decode()


class MovedKeyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        self.path = os.path.join(self.folder, "dash.json")

        cache = mock.patch.dict(resources._resources_object_map,
                                {resources.RESOURCE_CONFIGMAP: {}, resources.RESOURCE_SECRET: {}})
        cache.start()
        self.addCleanup(cache.stop)
        cache = mock.patch.dict(resources._resources_dest_folder_map,
                                {resources.RESOURCE_CONFIGMAP: {}, resources.RESOURCE_SECRET: {}})
        cache.start()
        self.addCleanup(cache.stop)

        response = SimpleNamespace(text="from url", content=b"from url")
        download = mock.patch.object(resources, "request", return_value=response)
        self.request = download.start()
        self.addCleanup(download.stop)

    def _apply(self, resource, data=None, binary_data=None):
        process = (resources._process_config_map if resource == resources.RESOURCE_CONFIGMAP
                   else resources._process_secret)
        item = SimpleNamespace(metadata=SimpleNamespace(namespace="default", name="dashboards"),
                               data=data, binary_data=binary_data)
        return process(self.folder, item, resource, False, False)

    def _read(self):
        with open(self.path) as f:
            return f.read()

    def test_config_map_key_moves_and_keeps_its_file(self):
        configmap = resources.RESOURCE_CONFIGMAP
        url = "http://example.invalid/dash.json"
        cases = [
            ("data to binaryData", {"data": {"dash.json": "old"}},
             {"binary_data": {"dash.json": _b64("new")}}, "new"),
            ("binaryData to data", {"binary_data": {"dash.json": _b64("old")}},
             {"data": {"dash.json": "new"}}, "new"),
            ("binaryData key updated", {"binary_data": {"dash.json": _b64("old")}},
             {"binary_data": {"dash.json": _b64("new")}}, "new"),
            ("url key to plain key", {"data": {"dash.json.url": url}},
             {"data": {"dash.json": "new"}}, "new"),
            ("plain key to url key", {"data": {"dash.json": "old"}},
             {"data": {"dash.json.url": url}}, "from url"),
        ]
        for name, old, new, expected in cases:
            with self.subTest(name):
                self._apply(configmap, **old)
                self.assertTrue(self._apply(configmap, **new))
                self.assertEqual(expected, self._read())

    def test_unchanged_file_moved_to_binary_data_is_not_rewritten(self):
        configmap = resources.RESOURCE_CONFIGMAP
        self._apply(configmap, data={"dash.json": "same"})
        self.assertFalse(self._apply(configmap, binary_data={"dash.json": _b64("same")}))
        self.assertEqual("same", self._read())

    def test_secret_key_renamed_to_url_key_keeps_its_file(self):
        secret = resources.RESOURCE_SECRET
        self._apply(secret, data={"dash.json": _b64("old")})
        self._apply(secret, data={"dash.json.url": _b64("http://example.invalid/dash.json")})
        self.assertEqual("from url", self._read())

    def test_failed_download_after_rename_keeps_the_existing_file(self):
        configmap = resources.RESOURCE_CONFIGMAP
        self._apply(configmap, data={"dash.json": "old"})
        self.request.return_value = SimpleNamespace(text="", content=b"")
        self.assertFalse(self._apply(configmap, data={"dash.json.url": "http://example.invalid/dash.json"}))
        self.assertEqual("old", self._read())

    def test_removed_key_still_removes_its_file(self):
        configmap = resources.RESOURCE_CONFIGMAP
        self._apply(configmap, data={"dash.json": "old"})
        self.assertTrue(self._apply(configmap, data={"other.json": "new"}))
        self.assertFalse(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main()

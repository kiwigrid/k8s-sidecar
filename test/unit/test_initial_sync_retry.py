"""
Unit tests for retrying the initial list-based sync on transient Kubernetes
API errors (#660).

Only the single API call is retried, not the whole sync: files that were
already written would count as unchanged in a second run, so SCRIPT and REQ_URL
would not be triggered.

Only the standard library is used, so these run with `python -m unittest
discover -s test/unit` and need no cluster.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.argv = [sys.argv[0]]  # helpers.py parses sys.argv with argparse at import time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from kubernetes import client  # noqa: E402
from kubernetes.client.rest import ApiException  # noqa: E402
from urllib3.exceptions import MaxRetryError  # noqa: E402

import client as sidecar_client  # noqa: E402
import resources  # noqa: E402
import sidecar  # noqa: E402

GATEWAY_TIMEOUT = ApiException(status=504, reason="Gateway Timeout")


def config_map(name):
    metadata = client.V1ObjectMeta(name=name, namespace="ns", resource_version="1")
    return client.V1ConfigMap(metadata=metadata, data={f"{name}.txt": "content"})


def page(*names, next_page=None):
    return client.V1ConfigMapList(items=[config_map(name) for name in names],
                                  metadata=client.V1ListMeta(_continue=next_page))


class ApiRetryTest(unittest.TestCase):
    """Runs the real list_resources() against a scripted CoreV1Api."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

        self.api = mock.create_autospec(client.CoreV1Api, instance=True)
        self.list_call = self.api.list_namespaced_config_map
        self.read_call = self.api.read_namespaced_config_map

        self._patch(mock.patch.dict(os.environ, {"ERROR_THROTTLE_SLEEP": "7"}))
        self._patch(mock.patch.object(resources.client, "CoreV1Api", return_value=self.api))
        self._patch(mock.patch.object(resources, "_initialize_kubeclient_configuration"))
        self._patch(mock.patch.object(resources, "get_api_client"))
        for cache in (resources._resources_version_map, resources._resources_object_map,
                      resources._resources_dest_folder_map):
            self._patch(mock.patch.dict(cache, {"configmap": {}}))
        self.sleep = self._patch(mock.patch.object(resources, "sleep"))
        self.execute = self._patch(mock.patch.object(resources, "execute"))

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _sync(self, resource_name="", **kwargs):
        resources.list_resources("label", None, self.folder, None, "GET", None, "ns", "folder",
                                 "configmap", False, "/script.sh", False, True, resource_name, False, **kwargs)

    def test_retries_a_gateway_timeout_until_the_list_succeeds(self):
        self.list_call.side_effect = [GATEWAY_TIMEOUT, ApiException(status=503), page("a")]

        self._sync(api_retries=3)

        self.assertEqual(["a.txt"], os.listdir(self.folder))
        self.assertEqual([mock.call(7), mock.call(7)], self.sleep.call_args_list)

    def test_retries_only_the_failed_page(self):
        self.list_call.side_effect = [page("a", next_page="token"), GATEWAY_TIMEOUT, page("b")]

        self._sync(api_retries=3)

        self.assertEqual([None, "token", "token"],
                         [call.kwargs["_continue"] for call in self.list_call.call_args_list])
        self.assertEqual(["a.txt", "b.txt"], sorted(os.listdir(self.folder)))

    def test_script_runs_if_only_files_before_the_failure_changed(self):
        with open(os.path.join(self.folder, "b.txt"), "w") as f:
            f.write("content")
        self.list_call.side_effect = [page("a", next_page="token"), GATEWAY_TIMEOUT, page("b")]

        self._sync(api_retries=3)

        self.execute.assert_called_once_with("/script.sh")

    def test_every_page_gets_the_full_number_of_retries(self):
        self.list_call.side_effect = [GATEWAY_TIMEOUT, page("a", next_page="token"), GATEWAY_TIMEOUT, page("b")]

        self._sync(api_retries=1)

        self.assertEqual(["a.txt", "b.txt"], sorted(os.listdir(self.folder)))

    def test_gives_up_after_the_configured_number_of_retries(self):
        self.list_call.side_effect = GATEWAY_TIMEOUT

        with self.assertRaises(ApiException) as ctx:
            self._sync(api_retries=3)

        self.assertEqual(504, ctx.exception.status)
        self.assertEqual(4, self.list_call.call_count, "one attempt plus three retries")
        self.assertEqual(3, self.sleep.call_count)

    def test_does_not_retry_permanent_errors(self):
        self.list_call.side_effect = ApiException(status=403, reason="Forbidden")

        with self.assertRaises(ApiException):
            self._sync(api_retries=3)

        self.assertEqual(1, self.list_call.call_count)

    def test_does_not_retry_connection_errors_again(self):
        """urllib3 has already retried them, on top of that it would take minutes to give up."""
        self.list_call.side_effect = MaxRetryError(None, "/api/v1/configmaps")

        with self.assertRaises(MaxRetryError):
            self._sync(api_retries=3)

        self.assertEqual(1, self.list_call.call_count)

    def test_does_not_retry_by_default(self):
        """The watch loop has its own error handling."""
        self.list_call.side_effect = GATEWAY_TIMEOUT

        with self.assertRaises(ApiException):
            self._sync()

        self.assertEqual(1, self.list_call.call_count)

    def test_retries_reading_a_named_resource(self):
        self.read_call.side_effect = [GATEWAY_TIMEOUT, config_map("a"), ApiException(status=404)]

        self._sync(resource_name="a,missing", api_retries=3)

        self.assertEqual(["a", "a", "missing"], [call.kwargs["name"] for call in self.read_call.call_args_list])
        self.assertEqual(["a.txt"], os.listdir(self.folder))

    def test_invalid_throttle_sleep_does_not_matter_while_the_api_is_healthy(self):
        os.environ["ERROR_THROTTLE_SLEEP"] = "0.5"
        self.list_call.side_effect = [page("a")]

        self._sync(api_retries=3)

        self.assertEqual(["a.txt"], os.listdir(self.folder))

    def test_invalid_throttle_sleep_is_named_in_the_error(self):
        os.environ["ERROR_THROTTLE_SLEEP"] = "0.5"
        self.list_call.side_effect = GATEWAY_TIMEOUT

        with self.assertRaisesRegex(ValueError, "ERROR_THROTTLE_SLEEP"):
            self._sync(api_retries=3)


class RealClientRetryTest(unittest.TestCase):
    """Runs list_resources() with the real Kubernetes client against a local HTTP server.

    The tests above mock the client. This one notices if an update of
    `kubernetes` or `urllib3` changes how an HTTP 504 is reported.
    """

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = os.path.join(folder.name, "out")

        self.statuses = []
        self.requests = []
        server = HTTPServer(("127.0.0.1", 0), self._handler())
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        kube_config = os.path.join(folder.name, "kubeconfig")
        with open(kube_config, "w") as f:  # JSON is valid YAML
            json.dump({"apiVersion": "v1", "kind": "Config", "current-context": "test",
                       "contexts": [{"name": "test", "context": {"cluster": "test", "user": "test"}}],
                       "clusters": [{"name": "test",
                                     "cluster": {"server": f"http://127.0.0.1:{server.server_port}"}}],
                       "users": [{"name": "test", "user": {}}]}, f)

        default_configuration = client.Configuration.get_default_copy()
        self.addCleanup(client.Configuration.set_default, default_configuration)
        for patcher in (mock.patch.object(sidecar_client, "KUBE_CONFIG_DEFAULT_LOCATION", kube_config),
                        mock.patch.dict(os.environ, {"ERROR_THROTTLE_SLEEP": "0", "NO_PROXY": "127.0.0.1"}),
                        *(mock.patch.dict(cache, {"configmap": {}}) for cache in (
                            resources._resources_version_map, resources._resources_object_map,
                            resources._resources_dest_folder_map))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _handler(self):
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status = test.statuses.pop(0)
                test.requests.append((self.path.partition("?")[0], status))
                if status == 200:
                    body = {"kind": "ConfigMapList", "apiVersion": "v1", "metadata": {"resourceVersion": "1"},
                            "items": [{"metadata": {"name": "a", "namespace": "ns", "resourceVersion": "1"},
                                       "data": {"a.txt": "content"}}]}
                else:
                    body = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": status}
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        return Handler

    def _sync(self):
        resources.list_resources("label", None, self.folder, None, "GET", None, "ns", "folder",
                                 "configmap", False, None, False, True, "", False, api_retries=3)

    def test_gateway_timeout_is_retried_and_the_file_is_written(self):
        self.statuses = [504, 200]

        self._sync()

        path = "/api/v1/namespaces/ns/configmaps"
        self.assertEqual([(path, 504), (path, 200)], self.requests)
        with open(os.path.join(self.folder, "a.txt")) as f:
            self.assertEqual("content", f.read())

    def test_forbidden_is_not_retried(self):
        self.statuses = [403, 200]

        with self.assertRaises(ApiException) as ctx:
            self._sync()

        self.assertEqual(403, ctx.exception.status)
        self.assertEqual(1, len(self.requests))


class SidecarStartupTest(unittest.TestCase):
    """main() must pass INITIAL_SYNC_RETRIES on, otherwise a transient 504 ends the startup."""

    def _run_main(self, **env):
        env = {"LABEL": "label", "FOLDER": "/tmp/out", "NAMESPACE": "ns", **env}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("builtins.open", mock.mock_open(read_data="ns")), \
                mock.patch.multiple(sidecar, start_health_server=mock.DEFAULT, mark_ready=mock.DEFAULT,
                                    watch_for_changes=mock.DEFAULT,
                                    _initialize_kubeclient_configuration=mock.DEFAULT), \
                mock.patch.object(sidecar, "list_resources", autospec=True) as list_mock:
            sidecar.main()
        list_mock.assert_called_once()
        return list_mock.call_args.kwargs["api_retries"]

    def test_watch_retries_five_times_by_default(self):
        self.assertEqual(5, self._run_main())

    def test_watch_uses_the_configured_number_of_retries(self):
        self.assertEqual(2, self._run_main(INITIAL_SYNC_RETRIES="2"))

    def test_list_uses_the_configured_number_of_retries(self):
        self.assertEqual(0, self._run_main(METHOD="LIST", INITIAL_SYNC_RETRIES="0"))

    def test_invalid_number_of_retries_is_named_in_the_error(self):
        with self.assertRaisesRegex(ValueError, "INITIAL_SYNC_RETRIES"):
            self._run_main(INITIAL_SYNC_RETRIES="many")


if __name__ == "__main__":
    unittest.main()

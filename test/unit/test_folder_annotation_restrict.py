"""
Unit tests for FOLDER_ANNOTATION_RESTRICT.

By default the folder annotation can point anywhere: absolute paths are used
as they are and relative paths may contain "..". With
FOLDER_ANNOTATION_RESTRICT=true the destination has to stay inside FOLDER, or
inside FOLDER/<namespace> with FOLDER_PER_NAMESPACE=true. A resource whose
annotation points elsewhere is skipped and treated as removed.

Only the standard library is used, so these run with `python -m unittest
discover -s test/unit` and need no cluster.
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]  # helpers.py parses sys.argv with argparse at import time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from kubernetes import client  # noqa: E402

import resources  # noqa: E402

ANNOTATION = "k8s-sidecar-target-directory"


def metadata(namespace="team-a", name="cm", folder=None):
    annotations = {ANNOTATION: folder} if folder is not None else None
    return client.V1ObjectMeta(name=name, namespace=namespace, annotations=annotations, resource_version="1")


def config_map(namespace="team-a", name="cm", folder=None, key="greeting", value="hello"):
    return client.V1ConfigMap(metadata=metadata(namespace, name, folder), data={key: value})


def secret(namespace="team-a", name="secret", folder=None, key="token"):
    return client.V1Secret(metadata=metadata(namespace, name, folder), data={key: "c2VjcmV0"})


class TempFolders(unittest.TestCase):

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = os.path.realpath(root.name)
        self.folder = os.path.join(self.root, "sync")
        self.outside = os.path.join(self.root, "outside")
        os.makedirs(self.folder)
        os.makedirs(self.outside)

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def restrict(self, value="true"):
        self._patch(mock.patch.dict(os.environ, {"FOLDER_ANNOTATION_RESTRICT": value}))


class DestinationFolderTest(TempFolders):

    def dest(self, folder=None, namespace="team-a", per_namespace=False):
        return resources._get_destination_folder(metadata(namespace, folder=folder), self.folder,
                                                 ANNOTATION, per_namespace)

    def test_default_allows_absolute_paths_outside_folder(self):
        self.assertEqual(self.outside, self.dest(self.outside))

    def test_default_allows_relative_paths_that_leave_folder(self):
        self.assertEqual(os.path.join(self.folder, "../outside"), self.dest("../outside"))

    def test_false_keeps_the_default(self):
        self.restrict("false")
        self.assertEqual(self.outside, self.dest(self.outside))

    def test_restrict_allows_relative_paths_inside_folder(self):
        self.restrict()
        self.assertEqual(os.path.join(self.folder, "dashboards"), self.dest("dashboards"))
        self.assertEqual(os.path.join(self.folder, "a/../b"), self.dest("a/../b"))

    def test_restrict_allows_absolute_paths_inside_folder(self):
        self.restrict()
        inside = os.path.join(self.folder, "dashboards")
        self.assertEqual(inside, self.dest(inside))

    def test_restrict_allows_folder_itself(self):
        self.restrict()
        self.assertEqual(self.folder, self.dest(self.folder))

    def test_restrict_rejects_absolute_paths_outside_folder(self):
        self.restrict()
        self.assertIsNone(self.dest(self.outside))
        self.assertIsNone(self.dest("/"))

    def test_restrict_rejects_relative_paths_that_leave_folder(self):
        self.restrict()
        self.assertIsNone(self.dest("../outside"))
        self.assertIsNone(self.dest("a/../../outside"))
        self.assertIsNone(self.dest(".."))

    def test_restrict_rejects_a_sibling_with_the_same_prefix(self):
        self.restrict()
        self.assertIsNone(self.dest(self.folder + "-other"))
        self.assertIsNone(self.dest("../sync-other"))

    def test_restrict_rejects_symlinks_that_leave_folder(self):
        self.restrict()
        os.symlink(self.outside, os.path.join(self.folder, "link"))
        self.assertIsNone(self.dest("link"))
        self.assertIsNone(self.dest("link/sub"))

    def test_restrict_is_case_insensitive(self):
        self.restrict("TRUE")
        self.assertIsNone(self.dest(self.outside))

    def test_restrict_keeps_resources_without_annotation_unchanged(self):
        self.restrict()
        self.assertEqual(self.folder, self.dest())
        self.assertEqual(os.path.join(self.folder, "team-a"), self.dest(per_namespace=True))

    def test_restrict_per_namespace_allows_paths_inside_the_namespace_folder(self):
        self.restrict()
        own = os.path.join(self.folder, "team-a")
        self.assertEqual(os.path.join(own, "dashboards"), self.dest("dashboards", per_namespace=True))
        self.assertEqual(os.path.join(own, "dashboards"),
                         self.dest(os.path.join(own, "dashboards"), per_namespace=True))

    def test_restrict_per_namespace_rejects_other_namespace_folders(self):
        self.restrict()
        self.assertIsNone(self.dest("../team-b", per_namespace=True))
        self.assertIsNone(self.dest(os.path.join(self.folder, "team-b"), per_namespace=True))

    def test_restrict_per_namespace_rejects_folder_itself(self):
        self.restrict()
        self.assertIsNone(self.dest("..", per_namespace=True))
        self.assertIsNone(self.dest(self.folder, per_namespace=True))


class SyncTest(TempFolders):
    """Runs the real list and watch paths with FOLDER_ANNOTATION_RESTRICT=true."""

    def setUp(self):
        super().setUp()
        self.restrict()
        self.api = mock.create_autospec(client.CoreV1Api, instance=True)
        self._patch(mock.patch.object(resources.client, "CoreV1Api", return_value=self.api))
        self._patch(mock.patch.object(resources, "_initialize_kubeclient_configuration"))
        self._patch(mock.patch.object(resources, "get_api_client"))
        self._patch(mock.patch.object(resources, "mark_ready"))
        self._patch(mock.patch.object(resources, "update_k8s_contact"))
        for cache in (resources._resources_version_map, resources._resources_object_map,
                      resources._resources_dest_folder_map):
            self._patch(mock.patch.dict(cache, {"configmap": {}, "secret": {}}))
        self.execute = self._patch(mock.patch.object(resources, "execute"))
        self.watch = self._patch(mock.patch.object(resources.watch, "Watch"))

    def list_sync(self, *items):
        self.api.list_namespaced_config_map.return_value = client.V1ConfigMapList(
            items=list(items), metadata=client.V1ListMeta())
        resources.list_resources("label", None, self.folder, None, "GET", None, "team-a", ANNOTATION,
                                 "configmap", False, "/script.sh", False, False, "", False)

    def watch_sync(self, *events, resource="configmap"):
        self.watch.return_value.stream.return_value = iter(
            [{"type": event_type, "object": item} for event_type, item in events])
        resources._watch_resource_iterator("label", None, self.folder, None, "GET", None, "team-a", ANNOTATION,
                                           resource, False, "/script.sh", False, False, False)

    def files(self):
        return sorted(os.path.relpath(os.path.join(path, name), self.root)
                      for path, _, names in os.walk(self.root) for name in names)

    def test_list_skips_a_resource_that_points_outside(self):
        self.list_sync(config_map(name="bad", folder="../outside", key="bad.txt"),
                       config_map(name="good", folder="dashboards", key="good.txt"))

        self.assertEqual(["sync/dashboards/good.txt"], self.files())

    def test_watch_skips_a_resource_that_points_outside(self):
        self.watch_sync(("ADDED", config_map(folder=self.outside)))

        self.assertEqual([], self.files())
        self.execute.assert_not_called()

    def test_watch_removes_the_files_of_a_resource_that_now_points_outside(self):
        self.watch_sync(("ADDED", config_map(folder="dashboards")),
                        ("MODIFIED", config_map(folder="../outside")))

        self.assertEqual([], self.files())
        self.assertEqual(2, self.execute.call_count)

    def test_watch_delete_of_a_rejected_resource_leaves_other_files_alone(self):
        with open(os.path.join(self.outside, "greeting"), "w") as f:
            f.write("keep me")

        self.watch_sync(("DELETED", config_map(folder="../outside")))

        self.assertEqual(["outside/greeting"], self.files())
        self.execute.assert_not_called()

    def test_watch_handles_secrets_the_same_way(self):
        self.watch_sync(("ADDED", secret(name="new", folder="../outside")),
                        ("ADDED", secret(name="old", folder="dashboards", key="old-token")),
                        ("MODIFIED", secret(name="old", folder="../outside", key="old-token")),
                        resource="secret")

        self.assertEqual([], self.files())

    def test_a_rejected_resource_does_not_remove_files_it_no_longer_owns(self):
        self.watch_sync(("ADDED", config_map(name="x", folder="dashboards")),
                        ("MODIFIED", config_map(name="x", folder="../outside")),
                        ("ADDED", config_map(name="y", folder="dashboards", value="from y")),
                        ("MODIFIED", config_map(name="x", folder="../outside")))

        self.assertEqual(["sync/dashboards/greeting"], self.files())
        with open(os.path.join(self.folder, "dashboards", "greeting")) as f:
            self.assertEqual("from y", f.read())

    def test_list_removes_the_files_of_a_resource_that_now_points_outside(self):
        self.list_sync(config_map(folder="dashboards"))
        self.list_sync(config_map(folder=self.outside))

        self.assertEqual([], self.files())
        self.assertEqual({}, resources._resources_object_map["configmap"])


if __name__ == "__main__":
    unittest.main()

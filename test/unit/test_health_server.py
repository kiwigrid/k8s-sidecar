"""
Unit tests for binding the health server (HEALTH_PORT).

Only the standard library is used, like test_liveness.py.
"""
import errno
import logging
import os
import socket
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

import healthz  # noqa: E402


class HealthServerBindTest(unittest.TestCase):

    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("HEALTH_HOST", None)
        server = healthz.ThreadingHTTPServer
        self.addCleanup(setattr, server, "address_family", server.address_family)

    def test_free_port_starts_the_server(self):
        server = healthz._create_health_http_server(0)
        self.addCleanup(server.server_close)
        self.assertNotEqual(0, server.server_address[1])

    def test_port_in_use_is_reported_as_such(self):
        """Two sidecars in one pod with the same HEALTH_PORT: the second one
        must fail with EADDRINUSE, not report that IPv6 is unavailable."""
        # Use the same address family for both listeners. An IPv4 socket
        # leaves the IPv6 port free on hosts with bindv6only enabled.
        first = self.enterContext(healthz._create_health_http_server(0))
        port = first.server_address[1]

        with patch.object(logging.getLogger("health_server"), "warning") as warning:
            with self.assertRaises(OSError) as ctx:
                self.enterContext(healthz._create_health_http_server(port))

        self.assertEqual(errno.EADDRINUSE, ctx.exception.errno)
        if first.socket.family == socket.AF_INET6:
            warning.assert_not_called()


if __name__ == "__main__":
    unittest.main()

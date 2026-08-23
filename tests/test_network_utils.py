import os
import sys
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.network_utils import local_lan_ip  # noqa: E402


class NetworkUtilsTests(unittest.TestCase):
    def test_explicit_lan_address_avoids_ambiguous_adapter_selection(self):
        with mock.patch.dict(
            os.environ, {"TELEROBOT_LAN_IP": "192.168.8.112"}, clear=True
        ), mock.patch("launcher.network_utils.socket.socket") as socket_factory:
            self.assertEqual(local_lan_ip(), "192.168.8.112")
        socket_factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()

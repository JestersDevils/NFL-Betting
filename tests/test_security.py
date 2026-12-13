"""Which Host headers the app serves: localhost always, private LAN addresses only with HOST=0.0.0.0."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nflbet.web.security import allowed_host, lan_names  # noqa: E402


class HostTest(unittest.TestCase):
    def test_localhost_always(self):
        for lan in (True, False):
            self.assertTrue(allowed_host("127.0.0.1", lan))
            self.assertTrue(allowed_host("localhost", lan))

    def test_lan_only_when_switched_on(self):
        self.assertTrue(allowed_host("192.168.0.101", True))
        self.assertTrue(allowed_host("10.0.0.5", True))
        self.assertTrue(allowed_host(next(iter(lan_names())), True))
        self.assertFalse(allowed_host("192.168.0.101", False))

    def test_public_addresses_and_other_names_refused(self):
        for h in ("8.8.8.8", "evil.example.com", "192.168.0.101.evil.com", ""):
            self.assertFalse(allowed_host(h, True))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: Linux capability helpers
"""

from unittest import TestCase, main

from udocker.utils import capabilities


class CapabilitiesTestCase(TestCase):
    """Docker capability names and the OCI CAP_ form"""

    def test_01_normalize(self):
        """Test01 docker names are accepted case-insensitively"""
        self.assertEqual(capabilities.normalize("SYS_ADMIN"), "CAP_SYS_ADMIN")
        self.assertEqual(capabilities.normalize("cap_sys_admin"),
                         "CAP_SYS_ADMIN")
        self.assertEqual(capabilities.normalize(" CAP_CHOWN "), "CAP_CHOWN")
        self.assertEqual(capabilities.normalize("ALL"), "ALL")
        self.assertEqual(capabilities.normalize("all"), "ALL")
        for value in ("", "BOGUS", "CAP_", "SYS_ADMIN_X"):
            with self.assertRaises(ValueError):
                capabilities.normalize(value)

    def test_02_parse(self):
        """Test02 a repeatable flag is normalized and de-duplicated"""
        self.assertEqual(
            capabilities.parse(["chown", "CAP_CHOWN", "SYS_ADMIN"]),
            ["CAP_CHOWN", "CAP_SYS_ADMIN"])
        self.assertEqual(capabilities.parse(["ALL", "CHOWN"]),
                         ["ALL", "CAP_CHOWN"])
        self.assertEqual(capabilities.parse(None), [])
        with self.assertRaises(ValueError):
            capabilities.parse(["NOPE"])

    def test_03_without(self):
        """Test03 dropping capabilities keeps the rest, ALL empties it"""
        defaults = ["CAP_KILL", "CAP_CHOWN", "CAP_NET_RAW"]
        self.assertEqual(
            capabilities.without(defaults, ["CAP_CHOWN"]),
            ["CAP_KILL", "CAP_NET_RAW"])
        self.assertEqual(capabilities.without(defaults, []), defaults)
        self.assertEqual(capabilities.without(defaults, ["CAP_BOGUS"]),
                         defaults)
        self.assertEqual(capabilities.without(defaults, ["CAP_CHOWN", "ALL"]),
                         [])


if __name__ == '__main__':
    main()

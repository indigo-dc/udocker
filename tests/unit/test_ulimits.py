#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: docker --ulimit parsing and application
"""

import os
import resource
from unittest import TestCase, main

from udocker.utils import ulimits


class UlimitsTestCase(TestCase):
    """--ulimit statements, OCI rlimits and process limits"""

    def test_01_parse(self):
        """Test01 valid statements, defaults and hard limits"""
        self.assertEqual(ulimits.parse("nofile=64"),
                         {"name": "nofile", "type": "RLIMIT_NOFILE",
                          "soft": 64, "hard": 64})
        self.assertEqual(ulimits.parse("nofile=64:128")["hard"], 128)
        self.assertEqual(ulimits.parse("nofile=-1")["soft"], -1)
        self.assertEqual(len(ulimits.parse_all(["nofile=1", "nproc=2"])), 2)

    def test_02_invalid(self):
        """Test02 malformed statements raise ValueError"""
        for statement in ("nofile", "bogus=1", "nofile=x", "nofile=1:2:3",
                          "nofile=", ""):
            with self.assertRaises(ValueError):
                ulimits.parse(statement)

    def test_03_oci(self):
        """Test03 OCI rlimits entries, unlimited becomes uint64 max"""
        entries = ulimits.oci_rlimits(["nofile=64:128", "nproc=-1"])
        self.assertEqual(entries[0], {"type": "RLIMIT_NOFILE",
                                      "soft": 64, "hard": 128})
        self.assertEqual(entries[1]["soft"], ulimits.UNLIMITED)
        self.assertEqual(entries[1]["hard"], ulimits.UNLIMITED)

    def test_04_apply(self):
        """Test04 process limits are applied and refuse hard raises"""
        limit = resource.RLIMIT_NOFILE
        saved = ulimits.apply(["nofile=64:128"])
        self.assertEqual(resource.getrlimit(limit), (64, 128))
        ulimits.restore(saved)
        with self.assertRaises(ValueError):
            ulimits.apply(["nofile=64:%d" % (ulimits.UNLIMITED,)])
        with self.assertRaises(ValueError):
            ulimits.apply(["nofile=128:64"])


    def test_05_parse_size(self):
        """Test05 docker memory sizes become bytes"""
        self.assertEqual(ulimits.parse_size("1024"), 1024)
        self.assertEqual(ulimits.parse_size("512m"), 512 * 1024 ** 2)
        self.assertEqual(ulimits.parse_size("1.5g"), int(1.5 * 1024 ** 3))
        self.assertEqual(ulimits.parse_size("64K"), 64 * 1024)
        for size in ("", "x", "0", "-1", "1x"):
            with self.assertRaises(ValueError):
                ulimits.parse_size(size)

    def test_06_prlimit(self):
        """Test06 another process limits can be read and lowered"""
        limit = resource.RLIMIT_NOFILE
        (soft, hard) = ulimits.prlimit(os.getpid(), "nofile")
        self.assertEqual((soft, hard), resource.getrlimit(limit))
        lowered = min(soft, 256)
        try:
            ulimits.prlimit(os.getpid(), "nofile", soft=lowered)
            self.assertEqual(resource.getrlimit(limit)[0], lowered)
        finally:
            ulimits.prlimit(os.getpid(), "nofile", soft=soft)
        self.assertEqual(resource.getrlimit(limit), (soft, hard))
        with self.assertRaises(ValueError):
            ulimits.prlimit(os.getpid(), "nofile", soft=hard + 1)


if __name__ == '__main__':
    main()

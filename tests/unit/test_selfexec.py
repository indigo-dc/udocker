#!/usr/bin/env python

# -*- coding: utf-8 -*-
"""
udocker unit tests: child process invocation in interpreter and frozen mode
"""

import sys
from unittest import TestCase, main
from unittest.mock import patch

from udocker import selfexec
from udocker.engine.base import _READONLY_WRAPPER
import collections

collections.Callable = collections.abc.Callable


class SelfExecTestCase(TestCase):
    """Test child_argv, readonly_argv and frozen-mode dispatch."""

    def test_01_child_argv_interpreter(self):
        """Test01 normal mode keeps python -m udocker.maincmd"""
        with patch.object(selfexec, "is_frozen", return_value=False):
            argv = selfexec.child_argv(["ps", "-a"])
        self.assertEqual(argv, [sys.executable, "-m", "udocker.maincmd",
                                "ps", "-a"])

    def test_02_child_argv_frozen(self):
        """Test02 frozen mode re-executes the binary with a hidden marker"""
        with patch.object(selfexec, "is_frozen", return_value=True):
            argv = selfexec.child_argv(["ps", "-a"])
        self.assertEqual(argv, [sys.executable, selfexec.MAINCMD_MARKER,
                                "ps", "-a"])

    def test_03_readonly_argv(self):
        """Test03 readonly wrapper keeps python -c or uses a hidden marker"""
        cmd = ["/bin/proot", "-r", "/root"]
        with patch.object(selfexec, "is_frozen", return_value=False):
            argv = selfexec.readonly_argv("/root", cmd)
        self.assertEqual(argv, [sys.executable, "-c", _READONLY_WRAPPER,
                                "/root"] + cmd)
        with patch.object(selfexec, "is_frozen", return_value=True):
            argv = selfexec.readonly_argv("/root", cmd)
        self.assertEqual(argv, [sys.executable, selfexec.READONLY_MARKER,
                                "/root"] + cmd)

    def test_04_dispatch_not_frozen(self):
        """Test04 dispatch is a no-op without a frozen executable"""
        argv = ["udocker", "--version"]
        with patch.object(selfexec, "is_frozen", return_value=False), \
                patch.object(sys, "argv", argv):
            self.assertFalse(selfexec.dispatch())
            self.assertEqual(sys.argv, argv)

    def test_05_dispatch_maincmd_marker(self):
        """Test05 the maincmd marker is removed before argument parsing"""
        with patch.object(selfexec, "is_frozen", return_value=True), \
                patch.object(sys, "argv", ["/bin/udocker",
                                           selfexec.MAINCMD_MARKER,
                                           "--version"]):
            self.assertFalse(selfexec.dispatch())
            self.assertEqual(sys.argv, ["/bin/udocker", "--version"])

    def test_06_dispatch_regular_command(self):
        """Test06 a normal frozen invocation reaches maincmd unchanged"""
        argv = ["/bin/udocker", "ps"]
        with patch.object(selfexec, "is_frozen", return_value=True), \
                patch.object(sys, "argv", argv):
            self.assertFalse(selfexec.dispatch())
            self.assertEqual(sys.argv, argv)

    def test_07_dispatch_readonly_missing_root(self):
        """Test07 the readonly marker without a root fails cleanly"""
        with patch.object(selfexec, "is_frozen", return_value=True), \
                patch.object(sys, "argv", ["/bin/udocker",
                                           selfexec.READONLY_MARKER]):
            with self.assertRaises(SystemExit):
                selfexec.dispatch()

    def test_08_dispatch_readonly_wrapper(self):
        """Test08 the readonly marker runs the wrapper with adjusted argv"""
        argv = ["/bin/udocker", selfexec.READONLY_MARKER, "/root",
                "/bin/proot", "-r", "/root"]
        with patch.object(selfexec, "is_frozen", return_value=True), \
                patch.object(sys, "argv", argv), \
                patch.object(selfexec, "_exec_readonly_wrapper") as mock_wrap:
            self.assertTrue(selfexec.dispatch())
            self.assertTrue(mock_wrap.called)
            self.assertEqual(sys.argv, ["/bin/udocker", "/root",
                                        "/bin/proot", "-r", "/root"])


if __name__ == '__main__':
    main()

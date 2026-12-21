#!/usr/bin/env python
"""
udocker unit tests: CPU limiter
"""

import os
import subprocess
import tempfile
import time
from unittest import TestCase, main
from udocker.utils import cpulimit

import collections

collections.Callable = collections.abc.Callable


class CpuLimiterTestCase(TestCase):
    """Test CpuLimiter()."""

    def test_01_process_tree(self):
        """Test01 a spawned child is part of the process tree"""
        proc = subprocess.Popen(["sleep", "2"])
        try:
            time.sleep(0.05)
            procs = cpulimit._processes(os.getpid())
            self.assertIn(proc.pid, procs)
        finally:
            proc.kill()
            proc.wait()

    def test_02_stop(self):
        """Test02 the limiter thread starts and stops cleanly"""
        limiter = cpulimit.CpuLimiter(0.1)
        limiter.start()
        limiter.stop()
        self.assertFalse(limiter.is_alive())

    def test_03_quota_file(self):
        """Test03 the quota file replaces the startup quota"""
        (handle, path) = tempfile.mkstemp()
        os.close(handle)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        limiter = cpulimit.CpuLimiter(0.5, path=path)
        limiter.start()
        try:
            self.assertEqual(limiter.quota(), 0.5)
            with open(path, "w") as filep:
                filep.write("0.25")
            self.assertEqual(limiter.quota(), 0.25)
        finally:
            limiter.stop()
        self.assertFalse(os.path.exists(path))


if __name__ == '__main__':
    main()

#!/usr/bin/env python

# -*- coding: utf-8 -*-
"""
udocker unit tests: baked and git build information
"""

from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker import cli
import collections

collections.Callable = collections.abc.Callable


class BuildInfoTestCase(TestCase):
    """Test _build_info() sources and fallback."""

    def setUp(self):
        cli._BUILD_INFO.clear()

    def tearDown(self):
        cli._BUILD_INFO.clear()

    @patch('udocker.cli.subprocess.Popen')
    def test_01_baked_wins(self, mock_popen):
        """Test01 baked commit/date is used without git"""
        with patch.object(cli, "BUILD_COMMIT", "9916495"), \
                patch.object(cli, "BUILD_DATE", "Mon Dec 21 09:33:27 2026"):
            self.assertEqual(cli._build_info(),
                             ("9916495", "Mon Dec 21 09:33:27 2026"))
        self.assertFalse(mock_popen.called)

    @patch('udocker.cli.subprocess.Popen')
    def test_02_git_fallback(self, mock_popen):
        """Test02 git checkout supplies commit/date when not baked"""
        proc = Mock()
        proc.returncode = 0
        proc.communicate.return_value = (
            "abc1234\nMon Dec 21 09:33:27 2026\n", "")
        mock_popen.return_value = proc
        with patch.object(cli, "BUILD_COMMIT", ""), \
                patch.object(cli, "BUILD_DATE", ""):
            self.assertEqual(cli._build_info(),
                             ("abc1234", "Mon Dec 21 09:33:27 2026"))
        self.assertTrue(mock_popen.called)

    @patch('udocker.cli.subprocess.Popen', side_effect=OSError("git missing"))
    def test_03_unknown_without_both(self, mock_popen):
        """Test03 no baked info and no git yields unknown"""
        with patch.object(cli, "BUILD_COMMIT", ""), \
                patch.object(cli, "BUILD_DATE", ""):
            self.assertEqual(cli._build_info(), ("unknown", "unknown"))


if __name__ == '__main__':
    main()

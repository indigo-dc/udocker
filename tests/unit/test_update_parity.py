#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: update echo and --memory-swap parity
"""

import os
import shutil
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker import compat
from udocker.cli import UdockerCLI
from udocker.cmdparser import CmdParser
from udocker.config import Config

UUID = "0123456789abcdef" * 4
SHORT_ID = UUID[:12]


class UpdateParityTestCase(TestCase):
    """update echoes the typed name and handles --memory-swap rootless"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        self.container_dir = os.path.join(self.base, "containers", UUID)
        os.makedirs(self.container_dir)

    def _cli(self, argv):
        """UdockerCLI with a fake repository and a parsed command line"""
        localrepo = Mock()
        localrepo.topdir = self.base
        localrepo.get_container_id.return_value = UUID
        localrepo.cd_container.return_value = self.container_dir
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            cli = UdockerCLI(localrepo)
        cmdp = CmdParser()
        cmdp.parse(["udocker"] + argv)
        return (cli, cmdp, localrepo)

    @staticmethod
    def _text(msg, method):
        """All arguments of every Msg.<method> call, joined"""
        calls = getattr(msg.return_value, method).call_args_list
        return " ".join(str(item) for call in calls for item in call[0])

    def test_01_memory_swap_unlimited(self):
        """Test01 update --memory-swap -1 is saved without a syscall"""
        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "update", "--memory-swap", "-1", "c1"])
        self.assertIsNone(refusal)
        self.assertIn("--memory-swap=-1", argv)
        (cli, cmdp, dummy) = self._cli(argv[1:])
        self.assertEqual(
            UdockerCLI._update_changes(cmdp), ({"memory_swap": -1}, ""))

        with patch('udocker.cli.Msg') as msg, \
                patch('udocker.cli.supervisor.is_running',
                      return_value=True), \
                patch('udocker.cli.supervisor.read_state',
                      return_value={"pid": 42}), \
                patch.object(UdockerCLI, "_is_runc_mode",
                             return_value=False), \
                patch('udocker.cli.extras.scan_procs', return_value={}), \
                patch('udocker.cli.extras.proc_tree', return_value=[]), \
                patch('udocker.cli.ulimits_util.prlimit') as prlimit, \
                patch('udocker.cli.supervisor.write_update') as write:
            self.assertEqual(cli.do_update(cmdp), 0)
        write.assert_called_once_with(self.container_dir, {"memory_swap": -1})
        self.assertFalse(prlimit.called)
        self.assertEqual(self._text(msg, "out"), "c1")

    def test_02_memory_swap_finite_refused(self):
        """Test02 --memory-swap 1g is refused with the rootless reason"""
        (cli, cmdp, dummy) = self._cli(["update", "--memory-swap=1g", "c1"])
        with patch('udocker.cli.Msg') as msg, \
                patch('udocker.cli.supervisor.write_update') as write, \
                patch('udocker.cli.ulimits_util.prlimit') as prlimit:
            self.assertEqual(cli.do_update(cmdp), 1)
        text = self._text(msg, "err")
        self.assertIn("invalid --memory-swap: 1g", text)
        self.assertIn("cgroup delegation", text)
        self.assertIn("only -1 (unlimited)", text)
        self.assertIn("rootless", text)
        self.assertFalse(write.called)
        self.assertFalse(prlimit.called)

    def test_03_update_echoes_typed_argument(self):
        """Test03 the success line is the typed name, not the stored uuid"""
        for typed in ("web1", SHORT_ID):
            (cli, cmdp, dummy) = self._cli(["update", "--memory=64m", typed])
            with patch('udocker.cli.Msg') as msg, \
                    patch('udocker.cli.supervisor.is_running',
                          return_value=False), \
                    patch('udocker.cli.supervisor.write_update'):
                self.assertEqual(cli.do_update(cmdp), 0)
            out = self._text(msg, "out")
            self.assertEqual(out, typed)
            self.assertNotIn(UUID, out)

    def test_04_block_io_refusal(self):
        """Test04 block IO flags name cgroup delegation, not generic limits"""
        block_io = ("--blkio-weight", "--blkio-weight-device",
                    "--io-maxbandwidth", "--io-maxiops",
                    "--device-read-bps", "--device-write-bps",
                    "--device-read-iops", "--device-write-iops")
        for page in ("update", "container update", "run"):
            for flag in block_io:
                (dummy, refusal, dummy2) = compat.rewrite(
                    ["udocker", page, flag, "500", "c"])
                self.assertEqual(
                    refusal, "%s: block IO limits need cgroup delegation"
                    % flag, (page, flag))

        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "update", "--device-cgroup-rule", "c 1:3 rwm", "c"])
        self.assertEqual(
            refusal, "--device-cgroup-rule: resource limits need"
            " cgroup delegation")

    def test_05_run_memory_swap_still_refused(self):
        """Test05 run/create --memory-swap stays refused by the shim"""
        for page in ("run", "create", "container run", "container create"):
            for value in ("1g", "-1"):
                (dummy, refusal, dummy2) = compat.rewrite(
                    ["udocker", page, "--memory-swap=" + value, "img"])
                self.assertEqual(
                    refusal, "--memory-swap: resource limits need"
                    " cgroup delegation", (page, value))
        self.assertEqual(compat.refusal_reason("--memory-swap"),
                         "resource limits need cgroup delegation")
        for page in ("update", "container update"):
            (argv, refusal, dummy2) = compat.rewrite(
                ["udocker", page, "--memory-swap=1g", "c"])
            self.assertIsNone(refusal, page)
            self.assertIn("--memory-swap=1g", argv)


if __name__ == '__main__':
    main()

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: --cap-drop and --device outside the R execution modes
"""

import os
import shutil
import sys
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker.cli import UdockerCLI
from udocker.cmdparser import CmdParser
from udocker.config import Config
from udocker.umain import UMain

CAP_WARNING = ("Warning: --cap-drop has no effect in this execution mode; "
               "the container already runs with the unprivileged user's "
               "capabilities")
DEVICE_ERROR = ("--device: device passthrough needs an R1-R3 execution mode;"
                " P/F/S cannot create device nodes rootless")


class SecurityModesTestCase(TestCase):
    """--cap-drop warns and --device fails where the kernel cannot apply"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        self.container_dir = os.path.join(self.base, "containers", "cid")
        os.makedirs(self.container_dir)

    def _cli(self, argv):
        """UdockerCLI with a fake repository and a parsed command line"""
        localrepo = Mock()
        localrepo.topdir = self.base
        localrepo.get_container_id.return_value = "cid"
        localrepo.cd_container.return_value = self.container_dir
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            cli = UdockerCLI(localrepo)
        cmdp = CmdParser()
        cmdp.parse(["udocker"] + argv)
        return (cli, cmdp, localrepo)

    @staticmethod
    def _engine():
        engine = Mock()
        engine.opt = {}
        return engine

    @staticmethod
    def _messages(mock_msg, method):
        calls = getattr(mock_msg.return_value, method).call_args_list
        return [" ".join(str(item) for item in call[0]) for call in calls]

    def test_01_run_cap_drop_p_mode_warns(self):
        """Test01 run --cap-drop in P1 warns once and keeps running"""
        (cli, cmdp, dummy) = self._cli(
            ["run", "-d", "--cap-drop", "ALL", "ubuntu"])
        engine = self._engine()
        with patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch.object(cli, '_run_detached', return_value=0), \
                patch('udocker.cli.Msg') as msg:
            exec_mode.return_value.get_mode.return_value = "P1"
            exec_mode.return_value.get_engine.return_value = engine
            self.assertEqual(cli.do_run(cmdp), 0)
        errors = self._messages(msg, "err")
        self.assertEqual(errors.count(CAP_WARNING), 1)
        self.assertEqual(len(errors), 1)

    def test_02_run_cap_drop_r_mode_is_silent(self):
        """Test02 run --cap-drop in R1 is applied by runc without a warning"""
        (cli, cmdp, dummy) = self._cli(
            ["run", "-d", "--cap-drop", "ALL", "ubuntu"])
        engine = self._engine()
        with patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch.object(cli, '_run_detached', return_value=0), \
                patch('udocker.cli.Msg') as msg:
            exec_mode.return_value.get_mode.return_value = "R1"
            exec_mode.return_value.get_engine.return_value = engine
            self.assertEqual(cli.do_run(cmdp), 0)
        for method in ("out", "err"):
            for text in self._messages(msg, method):
                self.assertNotIn("--cap-drop", text)

    def test_03_run_device_p_mode_fails(self):
        """Test03 run --device in P1 reports the missing Rn mode"""
        (cli, cmdp, dummy) = self._cli(
            ["run", "-d", "--device", "/dev/null", "ubuntu"])
        engine = self._engine()
        with patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch.object(cli, '_run_detached', return_value=0) as detach,\
                patch('udocker.cli.Msg') as msg:
            exec_mode.return_value.get_mode.return_value = "P1"
            exec_mode.return_value.get_engine.return_value = engine
            self.assertEqual(cli.do_run(cmdp), cli.STATUS_ERROR)
        self.assertFalse(detach.called)
        self.assertEqual(self._messages(msg, "err"),
                         ["Error: " + DEVICE_ERROR])

    def test_04_run_device_r_mode_is_accepted(self):
        """Test04 run --device in R1 reaches the runc engine"""
        (cli, cmdp, dummy) = self._cli(
            ["run", "-d", "--device", "/dev/null", "ubuntu"])
        engine = self._engine()
        with patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch.object(cli, '_run_detached', return_value=0), \
                patch('udocker.cli.Msg') as msg:
            exec_mode.return_value.get_mode.return_value = "R1"
            exec_mode.return_value.get_engine.return_value = engine
            self.assertEqual(cli.do_run(cmdp), 0)
        self.assertEqual(engine.opt["devices"], ["/dev/null"])
        for method in ("out", "err"):
            for text in self._messages(msg, method):
                self.assertNotIn("--device", text)

    def test_05_create_device_non_r_deletes_container(self):
        """Test05 create --device in P1 errors and drops the container"""
        argv = ["udocker", "create", "--device", "/dev/null", "ubuntu"]
        (cli, cmdp, localrepo) = self._cli(argv[1:])
        localrepo.set_container_name.return_value = True
        with patch.object(cli, "_create", return_value="cid"), \
                patch.object(sys, "argv", argv), \
                patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.Msg') as msg:
            exec_mode.return_value.get_mode.return_value = "P1"
            self.assertEqual(cli.do_create(cmdp), cli.STATUS_ERROR)
        exec_mode.assert_called_once_with(localrepo, "cid")
        localrepo.del_container.assert_called_once_with("cid", force=True)
        self.assertEqual(self._messages(msg, "err"),
                         ["Error: " + DEVICE_ERROR])
        self.assertFalse(os.path.exists(
            os.path.join(self.container_dir, "create.json")))

    def test_06_create_cap_drop_non_r_warns(self):
        """Test06 create --cap-drop in P1 warns when the mode is resolved"""
        argv = ["udocker", "create", "--cap-drop", "ALL", "ubuntu"]
        (cli, cmdp, localrepo) = self._cli(argv[1:])
        localrepo.set_container_name.return_value = True
        with patch.object(cli, "_create", return_value="cid"), \
                patch.object(sys, "argv", argv), \
                patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.Msg') as msg:
            exec_mode.return_value.get_mode.return_value = "P1"
            self.assertEqual(cli.do_create(cmdp), 0)
        exec_mode.assert_called_once_with(localrepo, "cid")
        errors = self._messages(msg, "err")
        self.assertEqual(errors.count(CAP_WARNING), 1)
        self.assertEqual(len(errors), 1)
        self.assertFalse(localrepo.del_container.called)

    def test_07_device_run_exit_status_125(self):
        """Test07 a refused --device exits with docker's status 125"""
        with patch('udocker.umain.LocalRepository') as localrepo, \
                patch('udocker.umain.os.geteuid', return_value=1000), \
                patch.object(UdockerCLI, 'do_install'), \
                patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'), \
                patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.Msg') as msg:
            localrepo.return_value.topdir = self.base
            localrepo.return_value.is_repo.return_value = True
            localrepo.return_value.get_container_id.return_value = "cid"
            localrepo.return_value.cd_container.return_value = \
                self.container_dir
            exec_mode.return_value.get_engine.return_value = self._engine()
            exec_mode.return_value.get_mode.return_value = "P1"
            umain = UMain(["udocker", "run", "--device", "/dev/null", "CID"])
            self.assertEqual(umain.execute(), 125)
        self.assertEqual(self._messages(msg, "err"),
                         ["Error: " + DEVICE_ERROR])


if __name__ == '__main__':
    main()

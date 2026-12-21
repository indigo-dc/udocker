#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: --gpus maps onto the nvidia mode
"""

import json
import os
import shutil
import sys
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker import compat
from udocker.cli import UdockerCLI
from udocker.cmdparser import CmdParser
from udocker.config import Config
from udocker.container.localrepo import LocalRepository
from udocker.umain import UMain

DEVICE_REQUESTS = [{"Driver": "", "Count": -1, "DeviceIDs": None,
                    "Capabilities": [["gpu"]], "Options": {}}]


class GpusTestCase(TestCase):
    """--gpus all switches the container to the nvidia mode"""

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

    def test_01_run_gpus_all(self):
        """Test01 run --gpus all sets the nvidia mode and records it"""
        (cli, cmdp, dummy) = self._cli(["run", "-d", "--gpus", "all", "ubuntu"])
        engine = self._engine()
        with patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.NvidiaMode') as nvidia, \
                patch.object(cli, '_run_detached', return_value=0), \
                patch('udocker.cli.Msg'):
            exec_mode.return_value.get_mode.return_value = "P1"
            exec_mode.return_value.get_engine.return_value = engine
            nvidia.return_value.get_mode.return_value = False
            nvidia.return_value.set_mode.return_value = True
            self.assertEqual(cli.do_run(cmdp), 0)
        nvidia.assert_called_once_with(cli.localrepo, "cid")
        nvidia.return_value.set_mode.assert_called_once_with()
        with open(os.path.join(self.container_dir, "gpus.json")) as filep:
            self.assertEqual(json.load(filep), {"gpus": "all"})

    def test_01b_run_already_nvidia(self):
        """Test01b a container already in nvidia mode is not set up again"""
        (cli, cmdp, dummy) = self._cli(["run", "-d", "--gpus", "all", "ubuntu"])
        engine = self._engine()
        with patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.NvidiaMode') as nvidia, \
                patch.object(cli, '_run_detached', return_value=0), \
                patch('udocker.cli.Msg'):
            exec_mode.return_value.get_mode.return_value = "P1"
            exec_mode.return_value.get_engine.return_value = engine
            nvidia.return_value.get_mode.return_value = True
            self.assertEqual(cli.do_run(cmdp), 0)
        self.assertFalse(nvidia.return_value.set_mode.called)

    def test_02_run_gpus_capabilities(self):
        """Test02 all,\"capabilities=...\" is accepted and requests all GPUs"""
        (cli, cmdp, dummy) = self._cli(
            ["run", "-d", "--gpus", 'all,"capabilities=compute,utility"',
             "ubuntu"])
        engine = self._engine()
        with patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.NvidiaMode') as nvidia, \
                patch.object(cli, '_run_detached', return_value=0), \
                patch('udocker.cli.Msg'):
            exec_mode.return_value.get_mode.return_value = "P1"
            exec_mode.return_value.get_engine.return_value = engine
            nvidia.return_value.get_mode.return_value = False
            nvidia.return_value.set_mode.return_value = True
            self.assertEqual(cli.do_run(cmdp), 0)
        self.assertTrue(nvidia.return_value.set_mode.called)

    def test_03_run_without_nvidia(self):
        """Test03 a host without nvidia libs returns the runtime error"""
        (cli, cmdp, dummy) = self._cli(["run", "-d", "--gpus", "all", "ubuntu"])
        engine = self._engine()
        with patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.NvidiaMode') as nvidia, \
                patch.object(cli, '_run_detached', return_value=0), \
                patch('udocker.cli.Msg') as msg:
            exec_mode.return_value.get_mode.return_value = "P1"
            exec_mode.return_value.get_engine.return_value = engine
            nvidia.return_value.get_mode.return_value = False
            nvidia.return_value.set_mode.return_value = False
            self.assertEqual(cli.do_run(cmdp), cli.STATUS_ERROR)
        text = " ".join(str(item) for item in msg.return_value.err.call_args[0])
        self.assertIn("the nvidia runtime is not available on this host", text)
        self.assertFalse(os.path.exists(
            os.path.join(self.container_dir, "gpus.json")))

    def test_04_run_device_selector_refused(self):
        """Test04 device=, count= and none are refused rootless"""
        for selector in ("device=0", "device=0,1", "count=2", "none"):
            (cli, cmdp, dummy) = self._cli(
                ["run", "-d", "--gpus", selector, "ubuntu"])
            with patch('udocker.cli.ExecutionMode'), \
                    patch('udocker.cli.Msg') as msg:
                self.assertEqual(cli.do_run(cmdp), cli.STATUS_ERROR, selector)
            text = " ".join(str(item)
                            for item in msg.return_value.err.call_args[0])
            self.assertIn("rootless udocker exposes all host GPUs", text)
            self.assertIn("use --gpus all", text)
        (cli, cmdp, dummy) = self._cli(
            ["run", "-d", "--gpus", "all,foo=1", "ubuntu"])
        with patch('udocker.cli.ExecutionMode'), \
                patch('udocker.cli.Msg') as msg:
            self.assertEqual(cli.do_run(cmdp), cli.STATUS_ERROR)
        self.assertIn("rootless udocker exposes all host GPUs",
                      " ".join(str(item)
                               for item in msg.return_value.err.call_args[0]))

    def test_04b_run_gpus_equals_form(self):
        """Test04b --gpus=all reaches do_run exactly like the spaced form"""
        (cli, cmdp, dummy) = self._cli(["run", "-d", "--gpus=all", "ubuntu"])
        engine = self._engine()
        with patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.NvidiaMode') as nvidia, \
                patch.object(cli, '_run_detached', return_value=0), \
                patch('udocker.cli.Msg'):
            exec_mode.return_value.get_mode.return_value = "P1"
            exec_mode.return_value.get_engine.return_value = engine
            nvidia.return_value.get_mode.return_value = False
            nvidia.return_value.set_mode.return_value = True
            self.assertEqual(cli.do_run(cmdp), 0)
        self.assertTrue(nvidia.return_value.set_mode.called)

    def test_05_refusal_exit_status(self):
        """Test05 a refused selector exits with docker's status 125"""
        with patch('udocker.umain.LocalRepository') as localrepo, \
                patch('udocker.umain.os.geteuid', return_value=1000), \
                patch.object(UdockerCLI, 'do_install'), \
                patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'), \
                patch('udocker.cli.Msg') as msg:
            localrepo.return_value.topdir = self.base
            localrepo.return_value.is_repo.return_value = True
            umain = UMain(["udocker", "run", "--gpus", "device=0",
                           "busybox"])
            self.assertEqual(umain.execute(), 125)
        text = " ".join(str(item)
                        for item in msg.return_value.err.call_args[0])
        self.assertIn("rootless udocker exposes all host GPUs", text)

    def test_06_create_records_request(self):
        """Test06 create --gpus all sets the mode, records it and does not run"""
        argv = ["udocker", "create", "--gpus", "all", "ubuntu"]
        (cli, cmdp, dummy) = self._cli(argv[1:])
        with patch.object(cli, "_create", return_value="cid"), \
                patch.object(sys, "argv", argv), \
                patch('udocker.cli.NvidiaMode') as nvidia, \
                patch('udocker.cli.supervisor.spawn') as spawn, \
                patch('udocker.cli.Msg'):
            nvidia.return_value.get_mode.return_value = False
            nvidia.return_value.set_mode.return_value = True
            self.assertEqual(cli.do_create(cmdp), 0)
        nvidia.assert_called_once_with(cli.localrepo, "cid")
        nvidia.return_value.set_mode.assert_called_once_with()
        self.assertFalse(cli.localrepo.del_container.called)
        self.assertFalse(spawn.called)
        with open(os.path.join(self.container_dir, "gpus.json")) as filep:
            self.assertEqual(json.load(filep), {"gpus": "all"})
        with open(os.path.join(self.container_dir, "create.json")) as filep:
            replay = json.load(filep)["argv"]
        self.assertIn("--gpus", replay)
        self.assertIn("all", replay)

    def test_06b_create_without_nvidia(self):
        """Test06b create --gpus all drops the container without nvidia"""
        argv = ["udocker", "create", "--gpus", "all", "ubuntu"]
        (cli, cmdp, dummy) = self._cli(argv[1:])
        with patch.object(cli, "_create", return_value="cid"), \
                patch.object(sys, "argv", argv), \
                patch('udocker.cli.NvidiaMode') as nvidia, \
                patch('udocker.cli.Msg') as msg:
            nvidia.return_value.get_mode.return_value = False
            nvidia.return_value.set_mode.return_value = False
            self.assertEqual(cli.do_create(cmdp), cli.STATUS_ERROR)
        cli.localrepo.del_container.assert_called_once_with("cid", force=True)
        text = " ".join(str(item) for item in msg.return_value.err.call_args[0])
        self.assertIn("the nvidia runtime is not available on this host", text)
        self.assertFalse(os.path.exists(
            os.path.join(self.container_dir, "gpus.json")))

    def test_07_inspect_device_requests(self):
        """Test07 inspect reports docker's HostConfig.DeviceRequests"""
        repo = LocalRepository(self.base)
        self.assertTrue(repo.create_repo())
        cid = "cafe1234-0000-0000-0000-000000000000"
        container_dir = os.path.join(self.base, "containers", cid)
        os.makedirs(os.path.join(container_dir, "ROOT"))
        with open(os.path.join(container_dir, "container.json"), "w") as fp:
            json.dump({"config": {"Cmd": ["sh"]}}, fp)
        with open(os.path.join(container_dir, "state.json"), "w") as fp:
            json.dump({"status": "exited", "exitcode": 0, "ports": []}, fp)
        with open(os.path.join(container_dir, "gpus.json"), "w") as fp:
            json.dump({"gpus": "all"}, fp)
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            cli = UdockerCLI(repo)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "inspect", cid])
        with patch('udocker.cli.Msg') as msg:
            self.assertEqual(cli.do_inspect(cmdp), 0)
        data = json.loads(msg.return_value.out.call_args[0][0])
        self.assertEqual(data[0]["HostConfig"]["DeviceRequests"],
                         DEVICE_REQUESTS)

    def test_08_inspect_without_gpus(self):
        """Test08 a container without --gpus reports no device requests"""
        repo = LocalRepository(self.base)
        self.assertTrue(repo.create_repo())
        cid = "cafe1234-0000-0000-0000-000000000000"
        container_dir = os.path.join(self.base, "containers", cid)
        os.makedirs(os.path.join(container_dir, "ROOT"))
        with open(os.path.join(container_dir, "container.json"), "w") as fp:
            json.dump({"config": {"Cmd": ["sh"]}}, fp)
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            cli = UdockerCLI(repo)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "inspect", cid])
        with patch('udocker.cli.Msg') as msg:
            self.assertEqual(cli.do_inspect(cmdp), 0)
        data = json.loads(msg.return_value.out.call_args[0][0])
        self.assertIsNone(data[0]["HostConfig"]["DeviceRequests"])

    def test_09_compat_passthrough(self):
        """Test09 compat no longer refuses --gpus on the run pages"""
        for argv in (["udocker", "run", "--gpus", "all", "busybox"],
                     ["udocker", "create", "--gpus=all", "busybox"],
                     ["udocker", "container", "run", "--gpus", "all",
                      "busybox"]):
            (result, refusal, dummy) = compat.rewrite(argv)
            self.assertIsNone(refusal, argv)
            self.assertIn("--gpus", " ".join(result), argv)
        self.assertEqual(compat.policy("run", "--gpus"), "supported")
        self.assertEqual(compat.policy("create", "--gpus"), "supported")
        self.assertEqual(compat.refusal_reason("--gpus"), "")


if __name__ == '__main__':
    main()

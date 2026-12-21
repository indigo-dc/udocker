#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: create records the --publish bindings like docker
"""

import json
import os
import shutil
import sys
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker import supervisor
from udocker.cli import UdockerCLI
from udocker.cmdparser import CmdParser
from udocker.config import Config


class CreatePublishTestCase(TestCase):
    """create -p normalizes, stores and publishes the mappings at create"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        self.container_dir = os.path.join(self.base, "containers", "cid")
        os.makedirs(self.container_dir)
        with open(os.path.join(self.container_dir, "container.json"),
                  "w") as filep:
            json.dump({"arch": "amd64", "os": "linux", "config": {}}, filep)

    def _cli(self):
        """UdockerCLI with a fake repository pointing at the temp container"""
        localrepo = Mock()
        localrepo.topdir = self.base
        localrepo.get_container_id.return_value = "cid"
        localrepo.cd_container.return_value = self.container_dir
        localrepo.get_container_name.return_value = ["mycontainer"]
        localrepo.get_containers_list.return_value = [
            ("cid", "alpine:latest", ["mycontainer"])]
        localrepo.isprotected_container.return_value = False
        localrepo.iswriteable_container.return_value = 1
        localrepo.get_size.return_value = 1024
        localrepo.set_container_name.return_value = True
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            return UdockerCLI(localrepo)

    def _create(self, options, mode="P1"):
        """Run create with a fake image and a resolved execution mode"""
        argv = ["udocker", "create"] + options + ["alpine", "sleep", "1"]
        cli = self._cli()
        cmdp = CmdParser()
        cmdp.parse(argv)
        with patch.object(cli, "_create", return_value="cid"), \
                patch.object(sys, "argv", argv), \
                patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.Msg') as msg:
            exec_mode.return_value.get_mode.return_value = mode
            status = cli.do_create(cmdp)
        exec_mode.assert_called_once_with(cli.localrepo, "cid")
        return (cli, status, msg)

    def _inspect(self, cli):
        """docker inspect of the created container as a dict"""
        cmdp = CmdParser()
        cmdp.parse(["udocker", "inspect", "cid"])
        with patch('udocker.cli.Msg') as msg, \
                patch('udocker.cli.ContainerStructure') as structure:
            structure.return_value.get_container_attr.return_value = \
                (self.container_dir, {})
            self.assertEqual(cli.do_inspect(cmdp), 0)
        return json.loads(msg.return_value.out.call_args[0][0])[0]

    def _ps(self, cli, fmt="{{.Status}} {{.Ports}}"):
        """ps -a rendered with the given template"""
        cmdp = CmdParser()
        cmdp.parse(["udocker", "ps", "-a", "--format=" + fmt])
        with patch('udocker.cli.Msg') as msg, \
                patch('udocker.cli.ExecutionMode') as exec_mode, \
                patch('udocker.cli.ContainerStructure') as structure:
            exec_mode.return_value.get_mode.return_value = "P1"
            structure.return_value.get_container_platform_fmt.return_value = \
                "linux/amd64"
            self.assertEqual(cli.do_ps(cmdp), 0)
        return msg.return_value.out.call_args[0][0]

    @staticmethod
    def _errors(mock_msg):
        calls = getattr(mock_msg.return_value, "err").call_args_list
        return [" ".join(str(item) for item in call[0]) for call in calls]

    def test_01_single_mapping(self):
        """Test01 create -p 18092:18092 shows the binding in inspect and ps"""
        (cli, status, dummy) = self._create(["-p", "18092:18092"])
        self.assertEqual(status, 0)
        binding = {"18092/tcp": [{"HostIp": "0.0.0.0",
                                  "HostPort": "18092"}]}
        data = self._inspect(cli)
        self.assertEqual(data["HostConfig"]["PortBindings"], binding)
        self.assertEqual(data["NetworkSettings"]["Ports"], binding)
        self.assertEqual(data["State"]["Status"], "created")
        line = self._ps(cli)
        self.assertIn("Created", line)
        self.assertIn("0.0.0.0:18092->18092/tcp", line)

    def test_02_range_is_expanded(self):
        """Test02 a host/container range records one binding per port"""
        (cli, status, dummy) = self._create(
            ["-p", "18095-18096:18095-18096"])
        self.assertEqual(status, 0)
        bindings = self._inspect(cli)["HostConfig"]["PortBindings"]
        self.assertEqual(sorted(bindings), ["18095/tcp", "18096/tcp"])
        self.assertEqual(bindings["18095/tcp"],
                         [{"HostIp": "0.0.0.0", "HostPort": "18095"}])
        self.assertEqual(bindings["18096/tcp"],
                         [{"HostIp": "0.0.0.0", "HostPort": "18096"}])
        line = self._ps(cli)
        self.assertIn("0.0.0.0:18095->18095/tcp", line)
        self.assertIn("0.0.0.0:18096->18096/tcp", line)

    def test_03_invalid_mapping_deletes_container(self):
        """Test03 a bad mapping fails create and leaves no container"""
        for spec in ("99999:80", "18097:18097/udp"):
            (cli, status, msg) = self._create(["-p", spec])
            self.assertEqual(status, cli.STATUS_ERROR, spec)
            cli.localrepo.del_container.assert_called_once_with(
                "cid", force=True)
            self.assertEqual(len(self._errors(msg)), 1, spec)
            self.assertTrue(self._errors(msg)[0].startswith("Error: "), spec)
            for name in ("create.json", "state.json"):
                self.assertFalse(os.path.exists(
                    os.path.join(self.container_dir, name)), spec)

    def test_04_host_address_in_p_mode_deletes_container(self):
        """Test04 an address cannot be published in the P1 mode"""
        (cli, status, msg) = self._create(
            ["-p", "127.0.0.1:18098:18098"], mode="P1")
        self.assertEqual(status, cli.STATUS_ERROR)
        cli.localrepo.del_container.assert_called_once_with("cid", force=True)
        self.assertEqual(
            self._errors(msg),
            ["Error: cannot publish 127.0.0.1:18098:18098 on a host address:"
             " PRoot remaps ports only, use an F or R execution mode"])
        self.assertFalse(os.path.exists(
            os.path.join(self.container_dir, "state.json")))

    def test_05_state_kept_created_until_start(self):
        """Test05 the created state is still Created and start replaces it"""
        (cli, status, dummy) = self._create(["-p", "18092:18092"])
        self.assertEqual(status, 0)
        self.assertEqual(supervisor.read_state(
            self.container_dir)["status"], "created")
        self.assertEqual(self._container_status(cli), "Created")
        port = [{"HostIp": "0.0.0.0", "HostPort": "18092"}]
        supervisor.write_state(self.container_dir, "running",
                               ports=["18092:18092"], pid=os.getpid())
        data = self._inspect(cli)
        self.assertEqual(data["State"]["Status"], "running")
        self.assertEqual(data["HostConfig"]["PortBindings"],
                         {"18092/tcp": port})
        self.assertTrue(self._ps(cli).startswith("Up "))
        supervisor.write_state(self.container_dir, "exited", 0)
        data = self._inspect(cli)
        self.assertEqual(data["State"]["Status"], "exited")
        self.assertEqual(data["HostConfig"]["PortBindings"],
                         {"18092/tcp": port})
        self.assertEqual(data["NetworkSettings"]["Ports"],
                         {"18092/tcp": port})
        self.assertTrue(self._ps(cli).startswith("Exited (0)"))

    def _container_status(self, cli):
        return cli._container_status(self.container_dir)


if __name__ == '__main__':
    main()

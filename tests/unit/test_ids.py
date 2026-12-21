#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: docker-like container ids and stop/rm stdout
"""

import json
import os
import shutil
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker.cli import UdockerCLI
from udocker.cmdparser import CmdParser
from udocker.config import Config
from udocker.container.localrepo import LocalRepository
from udocker.tools import container_hex_id, container_short_id

CID = "0b7f3e2a-1111-4222-8333-444455556666"


class ContainerIdTestCase(TestCase):
    """docker-like id projection, ps/inspect display and lookup"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base, True)
        self.repo = LocalRepository(self.base)
        self.repo.create_repo()
        self.container_dir = os.path.join(self.repo.containersdir, CID)
        os.makedirs(os.path.join(self.container_dir, "ROOT"))
        with open(os.path.join(self.container_dir, "container.json"),
                  "w") as fd:
            json.dump({"config": {"Cmd": ["true"]}}, fd)
        with open(os.path.join(self.container_dir, "state.json"), "w") as fd:
            json.dump({"status": "exited", "exitcode": 0}, fd)
        with open(os.path.join(self.container_dir, "imagerepo.name"),
                  "w") as fd:
            fd.write("busybox:latest\n")
        self.hex_id = container_hex_id(CID)

    def _cli(self, localrepo=None):
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            return UdockerCLI(localrepo or self.repo)

    def _ps(self, *args):
        cli = self._cli()
        cmdp = CmdParser()
        cmdp.parse(["udocker", "ps"] + list(args))
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.ExecutionMode') as execmode, \
                patch('udocker.cli.ContainerStructure') as structure, \
                patch('udocker.supervisor.reconcile'):
            execmode.return_value.get_mode.return_value = "P1"
            structure.return_value.get_container_platform_fmt.\
                return_value = "linux/amd64"
            self.assertEqual(cli.do_ps(cmdp), 0)
        return [str(call.args[0]) for call in
                mock_msg.return_value.out.call_args_list]

    def test_01_projection(self):
        """Test01 projection is 64 lowercase hex and stable"""
        self.assertRegex(self.hex_id, r"^[0-9a-f]{64}$")
        self.assertEqual(self.hex_id, container_hex_id(CID))

    def test_02_ps_ids(self):
        """Test02 ps shows 12 hex, --no-trunc and json show 64"""
        table = "\n".join(self._ps("-a"))
        self.assertIn(container_short_id(CID), table)
        self.assertIn(self.hex_id, "\n".join(self._ps("-a", "--no-trunc")))
        self.assertEqual(json.loads("".join(
            self._ps("-a", "--format", "json")))["ID"], self.hex_id)

    def test_03_inspect_id(self):
        """Test03 inspect Id is the full 64 hex id"""
        cli = self._cli()
        cmdp = CmdParser()
        cmdp.parse(["udocker", "inspect", CID])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_inspect(cmdp), 0)
        data = json.loads(mock_msg.return_value.out.call_args[0][0])
        self.assertEqual(data[0]["Id"], self.hex_id)

    def test_04_get_container_id_hex(self):
        """Test04 full hex id and its 12 char prefix resolve to the uuid"""
        self.assertEqual(self.repo.get_container_id(self.hex_id), CID)
        self.assertEqual(self.repo.get_container_id(self.hex_id[:12]), CID)

    def test_05_stop_rm_echo(self):
        """Test05 stop and rm echo the typed argument, rm prints no Info"""
        cli = self._cli()
        localrepo = Mock()
        localrepo.get_container_id.return_value = CID
        localrepo.cd_container.return_value = self.container_dir
        localrepo.isprotected_container.return_value = False
        localrepo.del_container.return_value = True
        cli.localrepo = localrepo
        typed = self.hex_id[:12]

        cmdp = CmdParser()
        cmdp.parse(["udocker", "stop", typed])
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.supervisor.is_running',
                      return_value=True), \
                patch('udocker.cli.supervisor.read_state',
                      return_value={"status": "running"}), \
                patch.object(cli, "_stop_container", return_value=0):
            self.assertEqual(cli.do_stop(cmdp), 0)
        self.assertEqual([call.args[0] for call in
                          mock_msg.return_value.out.call_args_list], [typed])

        cmdp = CmdParser()
        cmdp.parse(["udocker", "rm", typed])
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.supervisor.is_running',
                      return_value=False), \
                patch('udocker.supervisor.reconcile'):
            self.assertEqual(cli.do_rm(cmdp), 0)
        self.assertEqual([call.args[0] for call in
                          mock_msg.return_value.out.call_args_list], [typed])


if __name__ == '__main__':
    main()

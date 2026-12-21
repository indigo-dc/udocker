#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: docker-shaped stdout of start/pause/unpause/kill/
restart and commit, and the inspect missing-object error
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
from udocker.tools import container_hex_id

CID = "0b7f3e2a-1111-4222-8333-444455556666"
HEX = "ab" * 32
IMAGE_ID = HEX


class LifecycleOutputTestCase(TestCase):
    """the CLI echoes the typed container argument, docker style"""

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
        self.typed = self.hex_id[:12]

    def _cli(self, localrepo=None):
        localrepo = localrepo or self.repo
        if isinstance(localrepo, Mock):
            localrepo.topdir = "/home/user"
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            return UdockerCLI(localrepo)

    def _mock_repo(self):
        localrepo = Mock()
        localrepo.get_container_id.return_value = CID
        localrepo.cd_container.return_value = self.container_dir
        return localrepo

    @staticmethod
    def _cmd(argv):
        cmdp = CmdParser()
        cmdp.parse(argv)
        return cmdp

    @staticmethod
    def _stdout(mock_msg):
        return [call.args[0] for call in
                mock_msg.return_value.out.call_args_list]

    def test_01_start_echoes_typed_id(self):
        """Test01 start prints the typed short hex id, not the uuid"""
        localrepo = self._mock_repo()
        cli = self._cli(localrepo)
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.supervisor.read_conf',
                      return_value={"argv": ["true"]}), \
                patch('udocker.cli.supervisor.read_state',
                      return_value={"status": "exited"}), \
                patch('udocker.cli.supervisor.is_running',
                      return_value=False), \
                patch('udocker.cli.supervisor.clear_stopped'), \
                patch('udocker.cli.supervisor.spawn', return_value=True), \
                patch.object(cli, "_is_runc_mode", return_value=False):
            self.assertEqual(
                cli.do_start(self._cmd(["udocker", "start", self.typed])), 0)
        self.assertEqual(self._stdout(mock_msg), [self.typed])
        localrepo.get_container_id.assert_called_with(self.typed)

    def test_02_pause_echoes_typed_id(self):
        """Test02 pause prints the typed short hex id"""
        localrepo = self._mock_repo()
        cli = self._cli(localrepo)
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.supervisor.read_state',
                      return_value={"status": "running"}), \
                patch('udocker.cli.supervisor.is_running',
                      return_value=True), \
                patch('udocker.cli.supervisor.pause', return_value=True):
            self.assertEqual(
                cli.do_pause(self._cmd(["udocker", "pause", self.typed])), 0)
        self.assertEqual(self._stdout(mock_msg), [self.typed])

    def test_03_unpause_echoes_typed_id(self):
        """Test03 unpause prints the typed short hex id"""
        localrepo = self._mock_repo()
        cli = self._cli(localrepo)
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.supervisor.read_state',
                      return_value={"status": "paused"}), \
                patch('udocker.cli.supervisor.unpause', return_value=True):
            self.assertEqual(
                cli.do_unpause(self._cmd(["udocker", "unpause", self.typed])),
                0)
        self.assertEqual(self._stdout(mock_msg), [self.typed])

    def test_04_kill_echoes_typed_id(self):
        """Test04 kill prints the typed short hex id"""
        localrepo = self._mock_repo()
        cli = self._cli(localrepo)
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.supervisor.is_running',
                      return_value=True), \
                patch('udocker.cli.supervisor.signal_monitor',
                      return_value=0), \
                patch('udocker.supervisor.wait_stopped'), \
                patch('udocker.supervisor.reconcile'), \
                patch.object(cli, "_is_runc_mode", return_value=False):
            self.assertEqual(
                cli.do_kill(self._cmd(["udocker", "kill", self.typed])), 0)
        self.assertEqual(self._stdout(mock_msg), [self.typed])

    def test_05_restart_echoes_typed_id(self):
        """Test05 restart prints the typed short hex id"""
        localrepo = self._mock_repo()
        cli = self._cli(localrepo)
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.supervisor.read_conf',
                      return_value={"argv": ["true"]}), \
                patch('udocker.cli.supervisor.read_state',
                      return_value={"status": "exited"}), \
                patch('udocker.cli.supervisor.is_running',
                      return_value=False), \
                patch('udocker.cli.supervisor.clear_stopped'), \
                patch('udocker.cli.supervisor.spawn', return_value=True), \
                patch.object(cli, "_is_runc_mode", return_value=False):
            self.assertEqual(
                cli.do_restart(self._cmd(["udocker", "restart",
                                          self.typed])), 0)
        self.assertEqual(self._stdout(mock_msg), [self.typed])

    def test_06_commit_prints_image_id(self):
        """Test06 commit prints sha256: plus the committed image id"""
        localrepo = Mock()
        localrepo.get_container_id.return_value = CID
        localrepo.cd_imagerepo.return_value = ""
        cli = self._cli(localrepo)
        builder = Mock()
        builder.container_json = {}

        def _commit(dummy_repo, dummy_tag, message=None, author=None):
            builder.container_json["id"] = IMAGE_ID
            return True

        builder.commit.side_effect = _commit
        cmdp = self._cmd(["udocker", "commit", "CID", "myrepo/myimage:tag"])
        with patch('udocker.cli.ContainerBuilder',
                   return_value=builder), \
                patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_commit(cmdp), 0)
        self.assertEqual(self._stdout(mock_msg), ["sha256:" + IMAGE_ID])

    def test_07_commit_metadata_fallback(self):
        """Test07 commit falls back to the image metadata saved on disk"""
        localrepo = Mock()
        localrepo.get_container_id.return_value = CID
        localrepo.cd_imagerepo.side_effect = [False, True]
        localrepo.get_image_attributes.return_value = (
            {"id": "sha256:" + IMAGE_ID}, [])
        cli = self._cli(localrepo)
        builder = Mock()
        builder.commit.return_value = True
        builder.container_json = {}
        cmdp = self._cmd(["udocker", "commit", "CID", "myrepo/myimage:tag"])
        with patch('udocker.cli.ContainerBuilder',
                   return_value=builder), \
                patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_commit(cmdp), 0)
        self.assertEqual(self._stdout(mock_msg), ["sha256:" + IMAGE_ID])

    def test_08_inspect_missing(self):
        """Test08 inspect prints [] then the docker error, exit 1"""
        cli = self._cli()
        with patch('udocker.cli.Msg') as mock_msg:
            status = cli.do_inspect(self._cmd(["udocker", "inspect",
                                               "nosuch"]))
        self.assertEqual(status, 1)
        self.assertEqual(self._stdout(mock_msg), ["[]"])
        self.assertEqual(mock_msg.return_value.err.call_args[0][0],
                         "Error: No such object: nosuch")

    def test_09_inspect_found_and_missing(self):
        """Test09 inspect prints the found object and the error, exit 1"""
        cli = self._cli()
        with patch('udocker.cli.Msg') as mock_msg:
            status = cli.do_inspect(self._cmd(["udocker", "inspect",
                                               self.typed, "nosuch"]))
        self.assertEqual(status, 1)
        data = json.loads(self._stdout(mock_msg)[0])
        self.assertEqual([item["Id"] for item in data], [self.hex_id])
        self.assertEqual(mock_msg.return_value.err.call_args[0][0],
                         "Error: No such object: nosuch")


if __name__ == '__main__':
    main()

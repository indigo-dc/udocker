#!/usr/bin/env python
"""
udocker unit tests: UMain
"""

from unittest import TestCase, main
from unittest.mock import patch
from udocker.umain import UMain
from udocker.config import Config
import collections
import os
import shutil
import tempfile

collections.Callable = collections.abc.Callable


class UMainTestCase(TestCase):
    """Test UMain() class main udocker program."""

    def setUp(self):
        Config().getconf()

    def tearDown(self):
        pass

    def test_01_init(self):
        """Test01 UMain(argv) constructor."""
        argv = ["udocker", "-h"]
        udoc = UMain(argv)
        self.assertEqual(udoc.argv, argv)

    @patch('udocker.umain.Msg')
    @patch('udocker.umain.UdockerCLI')
    @patch('udocker.umain.LocalRepository')
    @patch('udocker.umain.os.geteuid')
    def test_02__prepare_exec(self, mock_getuid,
                              mock_local, mock_ucli, mock_msg):
        """Test02 UMain()._prepare_exec()."""
        argv = ["udocker", "-h"]
        mock_msg.level = 0
        mock_msg.VER = 4
        mock_getuid.return_value = 0
        with patch('sys.exit') as mock_exit:
            umain = UMain(argv)
            umain._prepare_exec()
            self.assertTrue(mock_exit.called)

        argv = ["udocker", "-h", "--debug", "--insecure"]
        mock_msg.level = 0
        mock_msg.VER = 4
        mock_getuid.return_value = 100
        mock_local.return_value.is_repo.return_value = True
        mock_local.return_value.create_repo.return_value = None
        mock_ucli.return_value = None
        umain = UMain(argv)
        umain._prepare_exec()
        self.assertTrue(mock_getuid.called)
        self.assertTrue(mock_local.return_value.is_repo.called)
        self.assertTrue(mock_ucli.called)

    @patch('udocker.umain.Msg')
    @patch('udocker.umain.UdockerCLI')
    def test_03_execute(self, mock_ucli, mock_msg):
        """Test03 UMain().execute()."""
        mock_msg.level = 0
        argv = ['udocker', '-h']
        mock_ucli.return_value.do_help.return_value = 0
        umain = UMain(argv)
        status = umain.execute()
        self.assertTrue(mock_ucli.return_value.do_help.called)
        self.assertEqual(status, 0)

        argv = ['udocker', '--version']
        mock_ucli.return_value.do_version.return_value = 0
        umain = UMain(argv)
        status = umain.execute()
        self.assertTrue(mock_ucli.return_value.do_version.called)
        self.assertEqual(status, 0)

        argv = ['udocker', 'install']
        mock_ucli.return_value.do_install.return_value = 0
        umain = UMain(argv)
        status = umain.execute()
        self.assertTrue(mock_ucli.return_value.do_install.called)
        self.assertEqual(status, 0)

        argv = ['udocker', 'showconf']
        mock_ucli.return_value.do_showconf.return_value = 0
        umain = UMain(argv)
        status = umain.execute()
        self.assertTrue(mock_ucli.return_value.do_showconf.called)
        self.assertEqual(status, 0)

        argv = ['udocker', 'stats']
        mock_ucli.return_value.do_stats.return_value = 0
        umain = UMain(argv)
        status = umain.execute()
        self.assertTrue(mock_ucli.return_value.do_stats.called)
        self.assertEqual(status, 0)

        argv = ['udocker', 'faking']
        umain = UMain(argv)
        status = umain.execute()
        self.assertEqual(status, 1)
    @patch('udocker.umain.Msg')
    @patch('udocker.umain.UdockerCLI')
    @patch('udocker.umain.LocalRepository')
    @patch('udocker.umain.os.geteuid')
    def test_07_docker_error_envelope(self, mock_getuid, mock_local,
                                      mock_ucli, mock_msg):
        """Test07 unknown command, help topic, unknown flag are docker shaped"""
        mock_msg.level = 0
        mock_getuid.return_value = 1000
        mock_local.return_value.is_repo.return_value = True
        umain = UMain(["udocker", "faking"])
        self.assertEqual(umain.execute(), 1)
        text = mock_msg.return_value.err.call_args[0][0]
        self.assertIn("udocker: unknown command: udocker faking", text)
        self.assertIn("Run 'udocker --help'", text)

        umain = UMain(["udocker", "help", "faking"])
        self.assertEqual(umain.execute(), 1)
        self.assertIn("unknown help topic: faking",
                      mock_msg.return_value.err.call_args[0][0])

        umain = UMain(["udocker", "ps", "--bogus"])
        with patch('udocker.cli.Msg') as mock_cli_msg:
            self.assertEqual(umain.execute(), 125)
        text = mock_cli_msg.return_value.err.call_args[0][0]
        self.assertIn("unknown flag: --bogus", text)
        self.assertIn("Usage:  udocker ps [OPTIONS]", text)

    @patch('udocker.umain.Msg')
    @patch('udocker.umain.UdockerCLI')
    @patch('udocker.umain.LocalRepository')
    @patch('udocker.umain.os.geteuid')
    def test_04_repo_path_expanded_and_created(self, mock_getuid,
                                               mock_local, mock_ucli,
                                               mock_msg):
        """Test04 --repo with ~ is expanded and a missing repo is created."""
        mock_msg.level = 0
        mock_getuid.return_value = 1000
        mock_local.return_value.is_repo.return_value = False
        mock_local.return_value.create_repo.return_value = True
        with patch('udocker.umain.os.path.isdir', return_value=False), \
                patch('udocker.umain.os.path.expanduser',
                      side_effect=lambda p: p.replace("~", "/home/u")):
            umain = UMain(["udocker", "--repo=~/repos/x", "images"])
            umain._prepare_exec()
        self.assertEqual(Config.conf['topdir'], "/home/u/repos/x")
        self.assertTrue(mock_local.return_value.create_repo.called)
        self.assertTrue(mock_ucli.called)

    @patch('udocker.umain.Msg')
    @patch('udocker.umain.UdockerCLI')
    @patch('udocker.umain.LocalRepository')
    @patch('udocker.umain.os.geteuid')
    def test_05_repo_populated_is_rejected(self, mock_getuid, mock_local,
                                           mock_ucli, mock_msg):
        """Test05 an existing non-repository directory is not taken over."""
        mock_msg.level = 0
        mock_getuid.return_value = 1000
        mock_local.return_value.is_repo.return_value = False
        with patch('udocker.umain.os.path.isdir', return_value=True), \
                patch('udocker.umain.os.listdir', return_value=["data"]):
            umain = UMain(["udocker", "--repo=/data/myrepo", "images"])
            with self.assertRaises(SystemExit):
                umain._prepare_exec()
        self.assertFalse(mock_local.return_value.create_repo.called)

    @patch('udocker.umain.Msg')
    @patch('udocker.umain.UdockerCLI')
    @patch('udocker.umain.LocalRepository')
    @patch('udocker.umain.os.geteuid')
    def test_06_repo_create_failure(self, mock_getuid, mock_local,
                                    mock_ucli, mock_msg):
        """Test06 a repository that cannot be created is a hard error."""
        mock_msg.level = 0
        mock_getuid.return_value = 1000
        mock_local.return_value.is_repo.return_value = False
        mock_local.return_value.create_repo.return_value = False
        with patch('udocker.umain.os.path.isdir', return_value=False):
            umain = UMain(["udocker", "--repo=/ro/repo", "images"])
            with self.assertRaises(SystemExit):
                umain._prepare_exec()
        self.assertFalse(mock_ucli.called)


class UMainCompletionTestCase(TestCase):
    """Dynamic shell completion served by udocker __complete"""

    def setUp(self):
        Config().getconf()

    def _complete(self, *argv):
        umain = UMain(["udocker", "__complete"] + list(argv))
        with patch('udocker.umain.Msg') as mock_msg:
            status = umain.execute()
        lines = [call.args[0] for call in
                 mock_msg.return_value.out.call_args_list]
        return (status, lines)

    def test_01_commands(self):
        """Test01 command names, prefix filtering and the directive line"""
        (status, lines) = self._complete("--word=")
        self.assertEqual(status, 0)
        self.assertIn("run", lines)
        self.assertIn("compose", lines)
        self.assertNotIn("container-prune", lines)
        self.assertEqual(lines[-1], ":4")
        (dummy, lines) = self._complete("--word=ru")
        self.assertEqual([line for line in lines if line != ":4"], ["run"])

    def test_02_flags(self):
        """Test02 command flags come from the help text, groups included"""
        (dummy, lines) = self._complete("--word=--", "ps")
        self.assertIn("--all", lines)
        self.assertIn("--format", lines)
        self.assertEqual(lines[-1], ":4")
        (dummy, lines) = self._complete("--word=", "container")
        self.assertIn("ls", lines)
        self.assertIn("run", lines)
        (dummy, lines) = self._complete("--word=", "compose")
        self.assertIn("up", lines)
        self.assertIn("ps", lines)
        (dummy, lines) = self._complete("--word=--", "compose", "up")
        self.assertIn("--build", lines)
        self.assertNotIn("--abort-on-container-exit", lines)
        (dummy, lines) = self._complete("--word=--execmode=F", "setup")
        self.assertEqual(lines, ["--execmode=F1", "--execmode=F2",
                                 "--execmode=F3", "--execmode=F4", ":4"])

    def test_03_paths(self):
        """Test03 path arguments ask for file completion"""
        (dummy, lines) = self._complete("--word=--repo=/tmp", "ps")
        self.assertEqual(lines, [":0"])
        (dummy, lines) = self._complete("--word=", "build")
        self.assertEqual(lines, [":0"])
        (dummy, lines) = self._complete("--word=", "exec", "web")
        self.assertEqual(lines, [":4"])
        (dummy, lines) = self._complete("--word=", "load", "-i")
        self.assertEqual(lines, [":0"])

    @patch('udocker.umain.LocalRepository')
    def test_04_repository_names(self, mock_local):
        """Test04 container, image and volume names come from the repo"""
        repo = mock_local.return_value
        repo.is_repo.return_value = True
        repo.get_containers_list.return_value = [
            ("0123456789ab-cdef", "busybox:latest", ["web"])]
        repo.get_imagerepos.return_value = [("busybox", "latest")]
        repo.get_volumes_list.return_value = ["data"]
        (dummy, lines) = self._complete("--word=", "start")
        self.assertIn("web", lines)
        self.assertIn("0123456789ab-cdef", lines)
        self.assertIn("0123456789ab", lines)
        (dummy, lines) = self._complete("--word=", "run")
        self.assertIn("busybox:latest", lines)
        self.assertIn("busybox", lines)
        self.assertIn("web", lines)
        (dummy, lines) = self._complete("--word=we", "exec")
        self.assertIn("web", lines)
        (dummy, lines) = self._complete("--word=", "exec", "web")
        self.assertEqual(lines, [":4"])
        (dummy, lines) = self._complete("--word=", "volume", "rm")
        self.assertIn("data", lines)
        (dummy, lines) = self._complete("--word=", "network", "inspect")
        self.assertIn("host", lines)
        self.assertIn("none", lines)

    def test_05_unknown(self):
        """Test05 unknown commands and words do not crash completion"""
        (dummy, lines) = self._complete("--word=", "nosuchcommand")
        self.assertEqual(lines, [":4"])
        (dummy, lines) = self._complete("--word=bogus", "container")
        self.assertEqual(lines, [":4"])
        (dummy, lines) = self._complete("--word=", "completion")
        self.assertIn("bash", lines)
        self.assertIn("fish", lines)

    def test_06_compose_services(self):
        """Test06 compose service names come from the compose file"""
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "compose.yml")
        with open(path, "w") as handle:
            handle.write("services:\n"
                         "  web:\n    image: busybox\n"
                         "  db:\n    image: redis\n")
        (dummy, lines) = self._complete("--word=", "compose", "-f", path,
                                        "up")
        self.assertIn("web", lines)
        self.assertIn("db", lines)
        self.assertEqual(lines[-1], ":4")
        (dummy, lines) = self._complete("--word=d", "compose", "-f", path,
                                        "up")
        self.assertIn("db", lines)
        self.assertNotIn("web", lines)
        (dummy, lines) = self._complete("--word=", "compose", "-f", path,
                                        "exec", "web")
        self.assertEqual(lines, [":0"])
        (dummy, lines) = self._complete("--word=w", "compose", "-f", path,
                                        "scale")
        self.assertIn("web=", lines)
        (dummy, lines) = self._complete("--word=", "compose", "-f", path,
                                        "version")
        self.assertEqual(lines, [":4"])
        (dummy, lines) = self._complete("--word=", "compose", "-f",
                                        os.path.join(directory, "none.yml"),
                                        "up")
        self.assertEqual(lines, [":4"])


if __name__ == '__main__':
    main()

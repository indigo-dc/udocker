#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: docker CLI compatibility (groups, ps/images output)
"""

import contextlib
import io
import json
import os
import shutil
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker.cli import UdockerCLI
from udocker.cmdparser import CmdParser
from udocker.config import Config
from udocker import supervisor
from udocker import __version__
from udocker.umain import expand_compat_argv
from udocker import manifest
from udocker.cli import _parse_time_arg
from udocker.tools import container_hex_id, container_short_id


class DockerCompatArgvTestCase(TestCase):
    """docker group syntax is rewritten to the udocker command"""

    def test_01_groups(self):
        """Test01 container/image/system groups and untouched commands"""
        self.assertEqual(expand_compat_argv(["udocker", "container", "ls"]),
                         ["udocker", "ps"])
        self.assertEqual(expand_compat_argv(["udocker", "container", "ls",
                                             "-a", "-q"]),
                         ["udocker", "ps", "-a", "-q"])
        self.assertEqual(expand_compat_argv(["udocker", "container", "rm",
                                             "web"]),
                         ["udocker", "rm", "web"])
        self.assertEqual(expand_compat_argv(["udocker", "image", "ls"]),
                         ["udocker", "images"])
        self.assertEqual(expand_compat_argv(["udocker", "image", "rm",
                                             "busybox"]),
                         ["udocker", "rmi", "busybox"])
        self.assertEqual(expand_compat_argv(["udocker", "image", "inspect",
                                             "busybox"]),
                         ["udocker", "inspect", "busybox"])
        self.assertEqual(expand_compat_argv(["udocker", "image", "prune"]),
                         ["udocker", "image", "prune"])
        self.assertEqual(expand_compat_argv(["udocker", "system", "df"]),
                         ["udocker", "system", "df"])
        self.assertEqual(expand_compat_argv(["udocker", "--repo=/r",
                                             "container", "ls"]),
                         ["udocker", "--repo=/r", "ps"])
        self.assertEqual(expand_compat_argv(["udocker", "ps", "-a"]),
                         ["udocker", "ps", "-a"])
        self.assertEqual(expand_compat_argv(["udocker", "container", "bogus"]),
                         ["udocker", "container", "bogus"])
        self.assertEqual(expand_compat_argv(["udocker", "container"]),
                         ["udocker", "container"])


class DockerCompatOutputTestCase(TestCase):
    """docker-like ps and images tables"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)

    @staticmethod
    def _cli(localrepo):
        localrepo.topdir = "/home/user"
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            return UdockerCLI(localrepo)

    def _container_dir(self, container_id, state, command=None):
        container_dir = os.path.join(self.base, "containers", container_id)
        os.makedirs(os.path.join(container_dir, "ROOT"))
        with open(os.path.join(container_dir, "state.json"), "w") as filep:
            json.dump(state, filep)
        container_json = {"config": {"Cmd": command or ["true"]}}
        with open(os.path.join(container_dir, "container.json"),
                  "w") as filep:
            json.dump(container_json, filep)
        return container_dir

    def _localrepo(self, dirs):
        localrepo = Mock()
        localrepo.get_containers_list.return_value = [
            (cid, "busybox:latest", names)
            for (cid, (dummy, names)) in dirs.items()]
        localrepo.cd_container.side_effect = \
            lambda cid: dirs[cid][0] if cid in dirs else ""
        localrepo.isprotected_container.return_value = False
        localrepo.iswriteable_container.return_value = 1
        localrepo.get_size.return_value = 2
        return localrepo

    def _run_ps(self, localrepo, *args):
        cli = self._cli(localrepo)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "ps"] + list(args))
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.ExecutionMode') as mock_exec, \
                patch('udocker.cli.ContainerStructure') as mock_structure, \
                patch('udocker.supervisor.reconcile'):
            mock_exec.return_value.get_mode.return_value = "P1"
            mock_structure.return_value.get_container_platform_fmt.\
                return_value = "linux/amd64"
            self.assertEqual(cli.do_ps(cmdp), 0)
        calls = mock_msg.return_value.out.call_args_list
        return "\n".join(str(call.args[0]) for call in calls)

    def test_02_ps_table(self):
        """Test02 ps hides stopped containers unless -a, docker columns"""
        running = self._container_dir(
            "run1", {"status": "running", "pid": os.getpid(),
                     "timestamp": "2026-11-10T10:00:00Z",
                     "ports": ["18080:80"]}, ["sleep", "60"])
        exited = self._container_dir(
            "ex1", {"status": "exited", "exitcode": 0,
                    "timestamp": "2026-11-10T10:00:00Z", "ports": []})
        with open(os.path.join(running, "health.json"), "w") as filep:
            json.dump({"Status": "healthy", "FailingStreak": 0}, filep)
        localrepo = self._localrepo({"run1": (running, ["web"]),
                                     "ex1": (exited, [])})
        out = self._run_ps(localrepo)
        self.assertIn("CONTAINER ID", out)
        self.assertIn("COMMAND", out)
        self.assertIn("PORTS", out)
        self.assertIn("web", out)
        self.assertIn("0.0.0.0:18080->80/tcp", out)
        self.assertIn("(healthy)", out)
        self.assertNotIn(container_short_id("ex1"), out)
        out_all = self._run_ps(localrepo, "-a")
        self.assertIn(container_short_id("ex1"), out_all)
        self.assertIn("Exited (0)", out_all)
        out_quiet = self._run_ps(localrepo, "-q")
        self.assertEqual(out_quiet.strip(), container_short_id("run1"))
        out_filter = self._run_ps(localrepo, "-f", "status=exited")
        self.assertIn(container_short_id("ex1"), out_filter)
        self.assertNotIn(container_short_id("run1"), out_filter)
        out_tmpl = self._run_ps(localrepo, "--format",
                                "{{.ID}} {{.Names}} {{.State}}")
        self.assertIn(container_short_id("run1") + " web running", out_tmpl)
        out_json = self._run_ps(localrepo, "--format", "json")
        record = json.loads(out_json)
        self.assertEqual(record["ID"], container_hex_id("run1"))
        self.assertEqual(record["Names"], "web")
        self.assertEqual(record["State"], "running")

    def _run_images(self, localrepo, *args):
        cli = self._cli(localrepo)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "images"] + list(args))
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_images(cmdp), 0)
        calls = mock_msg.return_value.out.call_args_list
        return "\n".join(str(call.args[0]) for call in calls)

    def test_03_images_table(self):
        """Test03 images prints REPOSITORY/TAG/ID/CREATED/SIZE and -q"""
        localrepo = Mock()
        localrepo.get_imagerepos.return_value = [("busybox", "latest")]
        localrepo.cd_imagerepo.return_value = "/repos/busybox/latest"
        localrepo.isprotected_imagerepo.return_value = False
        localrepo.get_layers.return_value = [("/x/aaa.layer", 1048576)]
        localrepo.load_json.return_value = None
        localrepo.get_image_attributes.return_value = (None, None)
        out = self._run_images(localrepo)
        self.assertIn("REPOSITORY", out)
        self.assertIn("busybox", out)
        self.assertIn("latest", out)
        self.assertIn("aaa", out)
        self.assertIn("1.00MB", out)
        out_quiet = self._run_images(localrepo, "-q")
        self.assertEqual(out_quiet.strip(), "aaa")
        out_tmpl = self._run_images(localrepo, "--format",
                                    "{{.Repository}}:{{.Tag}} {{.ID}}")
        self.assertEqual(out_tmpl.strip(), "busybox:latest aaa")
        out_json = self._run_images(localrepo, "--format", "json")
        record = json.loads(out_json)
        self.assertEqual(record["Repository"], "busybox")
        self.assertEqual(record["Tag"], "latest")
        self.assertEqual(record["ID"], "aaa")

    def test_05_inspect(self):
        """Test05 inspect prints docker-shaped JSON and templates"""
        from udocker.container.localrepo import LocalRepository
        repo = LocalRepository(self.base)
        self.assertTrue(repo.create_repo())
        cid = "cafe1234-0000-0000-0000-000000000000"
        container_dir = os.path.join(self.base, "containers", cid)
        os.makedirs(os.path.join(container_dir, "ROOT"))
        with open(os.path.join(container_dir, "container.json"), "w") as fp:
            json.dump({"config": {"Cmd": ["sh"], "Env": ["A=1"]},
                       "created": "2026-01-01T00:00:00Z"}, fp)
        with open(os.path.join(container_dir, "state.json"), "w") as fp:
            json.dump({"status": "exited", "exitcode": 7,
                       "timestamp": "2026-11-10T10:00:00Z",
                       "ports": []}, fp)
        with open(os.path.join(container_dir, "cmd.json"), "w") as fp:
            json.dump({"entrypoint": [], "cmd": ["echo", "hi"]}, fp)
        with open(os.path.join(container_dir, "volumes.json"), "w") as fp:
            json.dump(["vol1:/data"], fp)
        with open(os.path.join(container_dir, "labels.json"), "w") as fp:
            json.dump({"team": "infra"}, fp)
        with open(os.path.join(container_dir, "health.json"), "w") as fp:
            json.dump({"Status": "unhealthy", "FailingStreak": 2}, fp)
        self.assertTrue(repo.create_volume("vol1"))
        self.assertTrue(repo.set_container_name(cid, "web"))
        cli = self._cli(repo)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "inspect", cid])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_inspect(cmdp), 0)
        data = json.loads(mock_msg.return_value.out.call_args[0][0])
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["Id"], container_hex_id(cid))
        self.assertEqual(data[0]["Name"], "/web")
        self.assertEqual(data[0]["State"]["Status"], "exited")
        self.assertEqual(data[0]["State"]["ExitCode"], 7)
        self.assertEqual(data[0]["Config"]["Cmd"], ["echo", "hi"])
        self.assertEqual(data[0]["Mounts"][0]["Type"], "volume")
        self.assertEqual(data[0]["Mounts"][0]["Name"], "vol1")
        self.assertEqual(data[0]["HostConfig"]["NetworkMode"], "host")
        self.assertEqual(data[0]["Config"]["Labels"], {"team": "infra"})
        self.assertEqual(data[0]["State"]["Health"]["Status"], "unhealthy")
        cmdp = CmdParser()
        cmdp.parse(["udocker", "inspect", "-f", "{{.State.ExitCode}}",
                    "--type=container", cid])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_inspect(cmdp), 0)
        self.assertEqual(mock_msg.return_value.out.call_args[0][0], "7")

    def test_06_paused_ps(self):
        """Test06 paused containers are listed by default with docker text"""
        container_dir = self._container_dir(
            "pau1", {"status": "paused", "pid": os.getpid(),
                     "timestamp": "2026-11-10T10:00:00Z", "ports": []})
        localrepo = self._localrepo({"pau1": (container_dir, ["idle"])})
        out = self._run_ps(localrepo)
        self.assertIn(container_short_id("pau1"), out)
        self.assertIn("(Paused)", out)
        out_state = self._run_ps(localrepo, "--format", "{{.State}}")
        self.assertEqual(out_state.strip(), "paused")

    def test_07_info_and_version(self):
        """Test06 info and version print docker fields and templates"""
        from udocker import __version__
        localrepo = Mock()
        localrepo.get_containers_list.return_value = []
        localrepo.get_imagerepos.return_value = []
        localrepo.get_volumes_list.return_value = []
        cli = self._cli(localrepo)
        for argv in (["udocker", "info"], ["udocker", "version"]):
            cmdp = CmdParser()
            cmdp.parse(argv)
            with patch('udocker.cli.Msg') as mock_msg:
                self.assertEqual(getattr(cli, "do_" + argv[1])(cmdp), 0)
            self.assertTrue(mock_msg.return_value.out.called)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "info", "-f", "{{.ServerVersion}}"])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_info(cmdp), 0)
        self.assertEqual(mock_msg.return_value.out.call_args[0][0],
                         __version__)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "version", "-f", "{{.Server.Version}}"])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_version(cmdp), 0)
        self.assertEqual(mock_msg.return_value.out.call_args[0][0],
                         __version__)


    def test_04_generated_name(self):
        """Test04 unnamed containers get a docker style random name"""
        localrepo = Mock()
        localrepo.get_container_id.return_value = ""
        cli = self._cli(localrepo)
        name = cli._generated_container_name()
        self.assertIn("_", name)
        self.assertGreater(len(name), 4)

    def _run_info_like(self, method, argv, host="6.1.0", arch="amd64"):
        """Run do_version/do_info with fixed build and host values"""
        localrepo = Mock()
        localrepo.get_containers_list.return_value = []
        localrepo.get_imagerepos.return_value = []
        localrepo.get_volumes_list.return_value = []
        cli = self._cli(localrepo)
        cmdp = CmdParser()
        cmdp.parse(argv)
        out = io.StringIO()
        with patch('udocker.cli._build_info',
                   return_value=("abc1234", "Wed Dec  9 16:27:22 2026")), \
                patch('udocker.cli.HostInfo') as hostinfo, \
                contextlib.redirect_stdout(out):
            hostinfo.return_value.arch.return_value = arch
            hostinfo.return_value.oskernel.return_value = host
            hostinfo.return_value.osversion.return_value = "linux"
            status = method(cli, cmdp)
        return (status, out.getvalue())

    def test_07a_version_text_layout(self):
        """Test07a version prints the docker client and server blocks"""
        (status, out) = self._run_info_like(
            UdockerCLI.do_version, ["udocker", "version"])
        self.assertEqual(status, 0)
        lines = out.splitlines()
        self.assertEqual(lines[0], "Client:")
        self.assertEqual(lines[1], " Version:           %s" % __version__)
        self.assertEqual(lines[2], " API version:       1.44")
        self.assertEqual(lines[3], " Go version:        python %s"
                         % __import__("sys").version.split()[0])
        self.assertEqual(lines[4], " Git commit:        abc1234")
        self.assertEqual(lines[5], " Built:             Wed Dec  9"
                         " 16:27:22 2026")
        self.assertEqual(lines[6], " OS/Arch:           linux/amd64")
        self.assertEqual(lines[7], " Context:           default")
        self.assertEqual(lines[8], "")
        self.assertEqual(lines[9], "Server: udocker")
        self.assertEqual(lines[10], " Engine:")
        self.assertEqual(lines[11], "  Version:          %s" % __version__)
        self.assertEqual(lines[12], "  API version:      1.44"
                         " (minimum version 1.24)")
        self.assertEqual(lines[13], "  Go version:       %s" % lines[3][20:])
        self.assertEqual(lines[14], "  Git commit:       abc1234")
        self.assertEqual(lines[15], "  Built:            Wed Dec  9"
                         " 16:27:22 2026")
        self.assertEqual(lines[16], "  OS/Arch:          linux/amd64")
        self.assertEqual(lines[17], "  Experimental:     false")

    def test_07b_version_json_and_templates(self):
        """Test07b version --format json is docker key compatible"""
        (status, out) = self._run_info_like(
            UdockerCLI.do_version, ["udocker", "version", "--format=json"])
        self.assertEqual(status, 0)
        data = json.loads(out)
        self.assertEqual(sorted(data["Client"]),
                         ["ApiVersion", "Arch", "BuildTime", "Context",
                          "DefaultAPIVersion", "GitCommit", "GoVersion",
                          "Os", "Version"])
        self.assertEqual(data["Server"]["Platform"], {"Name": "udocker"})
        self.assertEqual(data["Server"]["MinAPIVersion"], "1.24")
        self.assertEqual(data["Server"]["Components"][0]["Name"], "Engine")
        self.assertEqual(data["Server"]["Components"][0]["Details"]
                         ["Experimental"], "false")
        (status, out) = self._run_info_like(
            UdockerCLI.do_version,
            ["udocker", "version", "-f", "{{.Client.APIVersion}} {{.Server.MinAPIVersion}}"])
        self.assertEqual(out.strip(), "1.44 1.24")

    def test_07c_short_version_flag(self):
        """Test07c --version and -v print the docker style short line"""
        for flag in ("--version", "-v", "-V"):
            (status, out) = self._run_info_like(
                UdockerCLI.do_version, ["udocker", flag])
            self.assertEqual(status, 0)
            self.assertEqual(out, "udocker version %s, build abc1234\n" % __version__)

    def test_07d_info_text_layout(self):
        """Test07d info prints the docker client and server layout"""
        (status, out) = self._run_info_like(
            UdockerCLI.do_info, ["udocker", "info"])
        self.assertEqual(status, 0)
        lines = out.splitlines()
        self.assertEqual(lines[0], "Client:")
        self.assertEqual(lines[1], " Version:    %s" % __version__)
        self.assertEqual(lines[2], " Context:    default")
        self.assertEqual(lines[3], " Debug Mode: false")
        self.assertEqual(lines[4], "")
        self.assertEqual(lines[5], "Server:")
        self.assertEqual(lines[6], " Containers: 0")
        self.assertEqual(lines[7], "  Running: 0")
        self.assertEqual(lines[8], "  Paused: 0")
        self.assertEqual(lines[9], "  Stopped: 0")
        self.assertEqual(lines[10], " Images: 0")
        self.assertEqual(lines[11], " Server Version: %s" % __version__)
        self.assertEqual(lines[12], " Storage Driver: udocker")
        self.assertEqual(lines[13], "  Repository: %s"
                         % str(Config.conf['topdir']))
        self.assertEqual(lines[14], " Logging Driver: udocker")
        self.assertEqual(lines[15], " Cgroup Driver: none")
        self.assertEqual(lines[16], " Plugins:")
        self.assertEqual(lines[17], "  Volume: local")
        self.assertEqual(lines[18], "  Network: host")
        self.assertEqual(lines[19], "  Log: udocker")
        self.assertEqual(lines[20], " Swarm: inactive")
        self.assertEqual(lines[25], " CPUs: %s" % (os.cpu_count() or 0))
        self.assertIn(" Total Memory: ", lines[26])
        self.assertIn(" Docker Root Dir: ", out)
        self.assertIn(" Insecure Registries:", out)
        self.assertIn("  127.0.0.0/8", out)
        self.assertEqual(lines[-1], " Live Restore Enabled: false")

    def test_07e_info_json_and_templates(self):
        """Test07e info --format json keeps the docker keys"""
        (status, out) = self._run_info_like(
            UdockerCLI.do_info, ["udocker", "info", "--format=json"])
        self.assertEqual(status, 0)
        data = json.loads(out)
        self.assertEqual(data["ServerVersion"], __version__)
        self.assertEqual(data["Driver"], "udocker")
        self.assertEqual(data["OSType"], "linux")
        self.assertEqual(data["Swarm"]["LocalNodeState"], "inactive")
        self.assertEqual(data["ClientInfo"]["Version"], __version__)
        self.assertNotIn("StorageDriver", data)
        self.assertNotIn("Volumes", data)
        (status, out) = self._run_info_like(
            UdockerCLI.do_info,
            ["udocker", "info", "-f",
             "{{.ServerVersion}} {{.ClientInfo.Context}}"])
        self.assertEqual(out.strip(), "%s default" % __version__)

    def test_08_network(self):
        """Test08 network ls/inspect and the root-only refusal"""
        localrepo = Mock()
        cli = self._cli(localrepo)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "network", "ls"])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_network(cmdp), 0)
        out = "\n".join(str(call.args[0]) for call in
                         mock_msg.return_value.out.call_args_list)
        self.assertIn("NETWORK ID", out)
        self.assertIn("host", out)
        self.assertIn("none", out)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "network", "ls", "--format", "json"])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_network(cmdp), 0)
        record = json.loads(
            mock_msg.return_value.out.call_args_list[0][0][0])
        self.assertEqual(record["Name"], "host")
        self.assertEqual(record["Driver"], "host")
        cmdp = CmdParser()
        cmdp.parse(["udocker", "network", "inspect", "host"])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_network(cmdp), 0)
        data = json.loads(mock_msg.return_value.out.call_args[0][0])
        self.assertEqual(data[0]["Name"], "host")
        for subcmd in ("inspect", "create"):
            cmdp = CmdParser()
            if subcmd == "inspect":
                cmdp.parse(["udocker", "network", "inspect", "nope"])
            else:
                cmdp.parse(["udocker", "network", "create", "foo"])
            with patch('udocker.cli.Msg'):
                self.assertEqual(cli.do_network(cmdp), 1)

    def test_09_stop_signal(self):
        """Test09 stop uses the signal and timeout recorded by run"""
        container_dir = self._container_dir(
            "stop1", {"status": "running", "pid": os.getpid(),
                      "timestamp": "2026-11-10T10:00:00Z", "ports": []})
        with open(os.path.join(container_dir, "stop.json"), "w") as filep:
            json.dump({"signal": "SIGQUIT", "timeout": 5}, filep)
        localrepo = Mock()
        localrepo.get_container_id.return_value = "stop1"
        localrepo.cd_container.return_value = container_dir
        cli = self._cli(localrepo)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "stop", "stop1"])
        with patch('udocker.cli.Msg'), \
                patch('udocker.cli.ExecutionMode') as mock_exec, \
                patch('udocker.cli.supervisor.stop_monitor',
                      return_value=0) as mock_stop:
            mock_exec.return_value.get_mode.return_value = "P1"
            self.assertEqual(cli.do_stop(cmdp), 0)
        mock_stop.assert_called_once_with(container_dir, 5, sig="SIGQUIT")

    def test_10_restart_policy(self):
        """Test10 restart policy validation, counters and stop marker"""
        cli = self._cli(Mock())
        for policy in ("always", "unless-stopped", "on-failure",
                       "on-failure:3", "no"):
            self.assertTrue(cli._valid_restart_policy(policy), policy)
        for policy in ("sometimes", "on-failure:x", "", None):
            self.assertFalse(cli._valid_restart_policy(policy), policy)
        container_dir = self._container_dir(
            "rs1", {"status": "exited", "exitcode": 3})
        self.assertTrue(cli._restart_requested("always", 0, container_dir))
        self.assertFalse(cli._restart_requested("on-failure", 0,
                                                container_dir))
        self.assertTrue(cli._restart_requested("on-failure", 3,
                                               container_dir))
        self.assertTrue(cli._restart_requested("on-failure:2", 3,
                                               container_dir))
        self.assertTrue(cli._restart_requested("on-failure:2", 3,
                                               container_dir))
        self.assertFalse(cli._restart_requested("on-failure:2", 3,
                                                container_dir))
        supervisor.mark_stopped(container_dir)
        self.assertFalse(cli._restart_requested("always", 3, container_dir))
        supervisor.clear_stopped(container_dir)


    def test_11_events(self):
        """Test11 event records, snapshot diff and filters"""
        cli = self._cli(Mock())
        record = cli._event_record(
            "start", {"id": "c1", "image": "busybox:latest", "name": "web"},
            1000)
        self.assertEqual(record["Type"], "container")
        self.assertEqual(record["Action"], "start")
        self.assertEqual(record["Actor"]["ID"], "c1")
        self.assertEqual(record["Actor"]["Attributes"]["name"], "web")
        self.assertEqual(record["time"], 1000)
        old = {}
        new = {"c1": {"id": "c1", "status": "running",
                      "image": "i", "name": "n"}}
        diff = cli._event_diff(old, new)
        self.assertEqual([item[0] for item in diff], ["create", "start"])
        paused = {"c1": {"id": "c1", "status": "paused",
                         "image": "i", "name": "n"}}
        self.assertEqual([item[0] for item in cli._event_diff(new, paused)],
                         ["pause"])
        self.assertEqual([item[0] for item in cli._event_diff(paused, new)],
                         ["unpause"])
        exited = {"c1": {"id": "c1", "status": "exited",
                         "image": "i", "name": "n"}}
        self.assertEqual([item[0] for item in cli._event_diff(new, exited)],
                         ["die"])
        self.assertEqual([item[0] for item in cli._event_diff(new, {})],
                         ["destroy"])
        self.assertTrue(cli._event_matches(
            "start", {"id": "c1", "name": "web", "image": "i"},
            ["type=container", "action=start"]))
        self.assertFalse(cli._event_matches(
            "die", {"id": "c1", "name": "web", "image": "i"},
            ["event=start"]))
        self.assertTrue(cli._event_matches(
            "die", {"id": "c1", "name": "web", "image": "i"},
            ["container=c1"]))
        import time as time_module
        self.assertAlmostEqual(_parse_time_arg("10m"),
                               time_module.time() - 600, delta=5)
        self.assertAlmostEqual(_parse_time_arg("1h30m"),
                               time_module.time() - 5400, delta=5)
        self.assertIsNotNone(_parse_time_arg("2026-11-10T10:00:00Z"))
        self.assertIsNone(_parse_time_arg("bad"))

    def test_12_prune_and_table(self):
        """Test12 container/image/network prune and table output"""
        localrepo = Mock()
        cli = self._cli(localrepo)
        with patch('udocker.cli.extras.system_prune',
                   return_value=0) as mock_prune:
            cmdp = CmdParser()
            cmdp.parse(["udocker", "container-prune", "-f"])
            self.assertEqual(cli.do_container_prune(cmdp), 0)
            mock_prune.assert_called_once_with(
                localrepo, "containers", True, until=None, labels=[])
        with patch('udocker.cli.extras.system_prune',
                   return_value=0) as mock_prune:
            cmdp = CmdParser()
            cmdp.parse(["udocker", "image", "prune", "-a", "-f"])
            self.assertEqual(cli.do_image(cmdp), 0)
            mock_prune.assert_called_once_with(
                localrepo, "images", True, all_images=True, dangling=None,
                until=None, labels=[])
        cmdp = CmdParser()
        cmdp.parse(["udocker", "network", "prune", "-f"])
        with patch('udocker.cli.Msg'):
            self.assertEqual(cli.do_network(cmdp), 0)

    def test_12a_prune_filters(self):
        """Test12a prune filters reach extras and bad filters fail"""
        localrepo = Mock()
        cli = self._cli(localrepo)
        with patch('udocker.cli.extras.system_prune',
                   return_value=0) as mock_prune:
            cmdp = CmdParser()
            cmdp.parse(["udocker", "image", "prune", "-f",
                        "--filter", "until=1h",
                        "--filter=dangling=false"])
            self.assertEqual(cli.do_image(cmdp), 0)
            options = mock_prune.call_args[1]
            self.assertIsNotNone(options["until"])
            self.assertIs(options["dangling"], False)
            self.assertFalse(options["all_images"])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cmdp = CmdParser()
            cmdp.parse(["udocker", "container-prune", "-f",
                        "--filter=until=bad"])
            self.assertEqual(cli.do_container_prune(cmdp), 1)
        self.assertIn("invalid filter", err.getvalue())
        with patch('udocker.cli.extras.system_prune', return_value=0):
            for bad_filter in ("--filter=label=", "--filter=bogus=1"):
                cmdp = CmdParser()
                cmdp.parse(["udocker", "container-prune", "-f", bad_filter])
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.do_container_prune(cmdp), 1)

    def test_13_ps_table_format(self):
        """Test13 ps --format 'table ...' prints docker-like columns"""
        container_dir = self._container_dir(
            "tab1", {"status": "running", "pid": os.getpid(),
                     "timestamp": "2026-11-10T10:00:00Z", "ports": []})
        localrepo = self._localrepo({"tab1": (container_dir, ["web"])})
        out = self._run_ps(localrepo, "--format",
                           "table {{.ID}}\t{{.Names}}")
        lines = out.splitlines()
        self.assertEqual(lines[0].split(), ["ID", "NAMES"])
        self.assertIn("web", lines[1])

    def test_14_health_config(self):
        """Test14 run health flags override image healthcheck metadata"""
        container_dir = self._container_dir(
            "hc1", {"status": "created"})
        with open(os.path.join(container_dir, "container.json"), "w") as fp:
            json.dump({"config": {"Healthcheck": {
                "Test": ["CMD", "true"], "Interval": 30000000000,
                "Retries": 3}}}, fp)
        cli = self._cli(Mock())
        config = cli._health_config(container_dir, {
            "healthcmd": "curl -f http://x", "healthinterval": "5s",
            "healthretries": "2", "healthstartperiod": "1m"})
        self.assertEqual(config["Test"],
                         ["CMD-SHELL", "curl -f http://x"])
        self.assertEqual(config["Interval"], 5.0)
        self.assertEqual(config["Retries"], 2)
        self.assertEqual(config["StartPeriod"], 60.0)
        image_config = cli._health_config(container_dir, {})
        self.assertEqual(image_config["Test"], ["CMD", "true"])
        self.assertEqual(image_config["Interval"], 30.0)
        self.assertIsNone(cli._health_config(container_dir,
                                             {"healthcmd": "NONE"}))

    def test_15_exec_p_mode(self):
        """Test15 exec runs through the engine in P/F and S1 modes"""
        localrepo = Mock()
        localrepo.get_container_id.return_value = "CID"
        localrepo.cd_container.return_value = "/containers/CID"
        cli = self._cli(localrepo)
        engine = Mock()
        engine.opt = {}
        engine.exec_command.return_value = 4
        exec_mode = Mock()
        exec_mode.get_mode.return_value = "P1"
        exec_mode.get_engine.return_value = engine
        cmdp = CmdParser()
        cmdp.parse(["udocker", "exec", "-e", "A=1", "CID", "sh", "-c",
                    "exit 4"])
        with patch('udocker.cli.ExecutionMode', return_value=exec_mode), \
                patch('udocker.cli.supervisor.is_running',
                      return_value=True):
            self.assertEqual(cli.do_exec(cmdp), 4)
        call = engine.exec_command.call_args
        self.assertEqual(call[0][0], "CID")
        self.assertEqual(call[0][1], ["sh", "-c", "exit 4"])
        self.assertEqual(call[1]["env_vars"], ["A=1"])
        cmdp = CmdParser()
        cmdp.parse(["udocker", "exec", "CID", "true"])
        exec_mode.get_mode.return_value = "S1"
        with patch('udocker.cli.ExecutionMode', return_value=exec_mode), \
                patch('udocker.cli.supervisor.is_running',
                      return_value=True), \
                patch('udocker.cli.Msg'):
            self.assertEqual(cli.do_exec(cmdp), 4)

    def test_15_exec_reuses_run_options(self):
        """Test15b exec applies user, tty and the recorded run options"""
        container_dir = self._container_dir("c1", {"status": "running"})
        with open(os.path.join(container_dir, "runopts.json"), "w") as fp:
            json.dump({"env": ["FOO=bar"], "hostname": "web"},
                      fp)
        with open(os.path.join(container_dir, "volumes.json"), "w") as fp:
            json.dump(["/tmp:/data"], fp)
        localrepo = Mock()
        localrepo.get_container_id.return_value = "c1"
        localrepo.cd_container.return_value = container_dir
        cli = self._cli(localrepo)
        engine = Mock()
        engine.opt = {}
        engine.exec_command.return_value = 0
        exec_mode = Mock()
        exec_mode.get_mode.return_value = "P1"
        exec_mode.get_engine.return_value = engine
        cmdp = CmdParser()
        cmdp.parse(["udocker", "exec", "-u", "1000", "-t", "-i",
                    "c1", "id"])
        with patch('udocker.cli.ExecutionMode', return_value=exec_mode), \
                patch('udocker.cli.supervisor.is_running',
                      return_value=True):
            self.assertEqual(cli.do_exec(cmdp), 0)
        self.assertEqual(engine.opt["user"], "1000")
        self.assertTrue(engine.opt["tty"])
        self.assertTrue(engine.opt["interactive"])
        self.assertEqual(engine.opt["hostname"], "web")
        self.assertEqual(engine.opt["vol"], ["/tmp:/data"])
        self.assertEqual(dict(list(engine.opt["env"]))["FOO"], "bar")

    def test_15_run_options_roundtrip(self):
        """Test15c run options are saved and read back for exec"""
        container_dir = self._container_dir("c2", {"status": "created"})
        cli = self._cli(Mock())
        cli._save_run_options(container_dir, {
            "env": ["A=1"], "vol": ["/tmp:/data"], "hostname": "web",
            "hostauth": True, "dns": ["1.2.3.4"]})
        recorded = cli._recorded_run_options(container_dir)
        self.assertEqual(dict(list(recorded["env"]))["A"], "1")
        self.assertEqual(recorded["hostname"], "web")
        self.assertTrue(recorded["hostauth"])
        self.assertEqual(recorded["dns"], ["1.2.3.4"])
        self.assertNotIn("vol", recorded)
        self.assertEqual(cli._saved_volumes(container_dir), [])
        recorded = cli._recorded_run_options("/nonexistent")
        self.assertEqual(recorded, {})

    def test_15_exec_r_mode_tty(self):
        """Test15d exec -t passes a tty to runc even without a host tty"""
        container_dir = self._container_dir("r1", {"status": "running"})
        localrepo = Mock()
        localrepo.get_container_id.return_value = "r1"
        localrepo.cd_container.return_value = container_dir
        cli = self._cli(localrepo)
        exec_mode = Mock()
        exec_mode.get_mode.return_value = "R1"
        cmdp = CmdParser()
        cmdp.parse(["udocker", "exec", "-t", "r1", "true"])
        with patch('udocker.cli.ExecutionMode', return_value=exec_mode), \
                patch('udocker.cli.supervisor.is_running',
                      return_value=True), \
                patch.object(cli, '_runc_engine',
                             return_value=(None, "/usr/bin/runc")), \
                patch('udocker.cli.supervisor.exec_command',
                      return_value=0) as mock_exec:
            self.assertEqual(cli.do_exec(cmdp), 0)
        self.assertTrue(mock_exec.call_args[1]["tty"])

    def test_16_completion(self):
        """Test16 completion prints dynamic bash/zsh/fish scripts"""
        cli = self._cli(Mock())
        for (shell, markers) in (
                ("bash", ("_udocker", "__complete", "COMP_WORDS")),
                ("zsh", ("#compdef udocker", "__complete", "compdef")),
                ("fish", ("complete -c udocker", "__complete",
                          "commandline"))):
            cmdp = CmdParser()
            cmdp.parse(["udocker", "completion", shell])
            with patch('udocker.cli.Msg') as mock_msg:
                self.assertEqual(cli.do_completion(cmdp), 0)
            out = mock_msg.return_value.out.call_args[0][0]
            for marker in markers:
                self.assertIn(marker, out)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "completion", "tcsh"])
        with patch('udocker.cli.Msg'):
            self.assertEqual(cli.do_completion(cmdp), 1)

    def test_17_attach(self):
        """Test17 attach parses its flags and relays through the supervisor"""
        localrepo = Mock()
        localrepo.get_container_id.return_value = "CID"
        localrepo.cd_container.return_value = "/containers/CID"
        cli = self._cli(localrepo)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "attach", "--no-stdin",
                    "--detach-keys=ctrl-a", "--sig-proxy=false", "CID"])
        with patch('udocker.cli.supervisor.attach', return_value=3) as attach:
            self.assertEqual(cli.do_attach(cmdp), 3)
        self.assertEqual(attach.call_args[0][0], "/containers/CID")
        kwargs = attach.call_args[1]
        self.assertTrue(kwargs["no_stdin"])
        self.assertEqual(kwargs["detach_keys"], "ctrl-a")
        self.assertFalse(kwargs["sig_proxy"])
        self.assertTrue(callable(kwargs["kill_func"]))
        cmdp = CmdParser()
        cmdp.parse(["udocker", "attach", "CID"])
        with patch('udocker.cli.supervisor.attach', return_value=0) as attach:
            self.assertEqual(cli.do_attach(cmdp), 0)
        kwargs = attach.call_args[1]
        self.assertFalse(kwargs["no_stdin"])
        self.assertEqual(kwargs["detach_keys"], "ctrl-p,ctrl-q")
        self.assertTrue(kwargs["sig_proxy"])
        localrepo.get_container_id.return_value = ""
        cmdp = CmdParser()
        cmdp.parse(["udocker", "attach", "missing"])
        with patch('udocker.cli.Msg'):
            self.assertEqual(cli.do_attach(cmdp), 1)

    def test_18_inspect_template_blocks(self):
        """Test18 inspect --format runs if and range blocks"""
        cli = self._cli(Mock())
        item = {"Name": "web", "State": {"Running": True},
                "Config": {"Env": ["A=1", "B=2"]}}
        cmdp = CmdParser()
        cmdp.parse(["udocker", "inspect", "-f",
                    "{{if .State.Running}}up{{end}} "
                    "{{range .Config.Env}}{{println .}}{{end}}", "web"])
        with patch.object(cli, '_inspect_one', return_value=item), \
                patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_inspect(cmdp), 0)
        out = mock_msg.return_value.out.call_args[0][0]
        self.assertEqual(out, "up A=1\nB=2\n")


class ManifestCommandTestCase(TestCase):
    """docker manifest create/annotate/push/rm against a local store"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        self.localrepo = Mock()
        self.localrepo.topdir = self.base
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            self.cli = UdockerCLI(self.localrepo)

    def _cmdp(self, *args):
        cmdp = CmdParser()
        cmdp.parse(["udocker", "manifest"] + list(args))
        return cmdp

    @staticmethod
    def _image_info(digest, arch="amd64", size=10):
        return (digest, size,
                "application/vnd.docker.distribution.manifest.v2+json",
                {"schemaVersion": 2, "config": {"digest": "sha256:cfg"}})

    def _create(self, *args):
        return self.cli.do_manifest(self._cmdp("create", *args))

    def test_01_create(self):
        """Test01 create stores a descriptor with the registry digest"""
        self.cli.dockerioapi.get_manifest_info.return_value = \
            self._image_info("sha256:" + "a" * 64)
        self.cli.dockerioapi.get_image_config.return_value = \
            {"architecture": "amd64", "os": "linux"}
        self.assertEqual(self._create("myrepo/tool:multi",
                                      "myrepo/tool:amd64"), 0)
        path = os.path.join(self.base, "manifests", "myrepo", "tool",
                            "multi", "manifest.json")
        self.assertTrue(os.path.isfile(path))
        with open(path, "r") as filep:
            stored = json.load(filep)
        self.assertEqual(stored["mediaType"],
                         "application/vnd.docker.distribution."
                         "manifest.list.v2+json")
        self.assertEqual(stored["manifests"][0]["digest"],
                         "sha256:" + "a" * 64)
        self.assertEqual(stored["manifests"][0]["platform"],
                         {"architecture": "amd64", "os": "linux"})
        self.assertEqual(self._create("myrepo/tool:multi",
                                      "myrepo/tool:amd64"), 1)
        self.assertEqual(self._create("myrepo/tool:multi",
                                      "myrepo/tool:arm64"), 1)

    def test_02_create_amend(self):
        """Test02 --amend appends another manifest to the list"""
        self.cli.dockerioapi.get_manifest_info.side_effect = [
            self._image_info("sha256:" + "a" * 64),
            self._image_info("sha256:" + "b" * 64, arch="arm64"),
        ]
        self.cli.dockerioapi.get_image_config.side_effect = [
            {"architecture": "amd64", "os": "linux"},
            {"architecture": "arm64", "os": "linux"},
        ]
        self.assertEqual(self._create("myrepo/tool:multi",
                                      "myrepo/tool:amd64"), 0)
        self.assertEqual(self._create("--amend", "myrepo/tool:multi",
                                      "myrepo/tool:arm64"), 0)
        stored = manifest.load(self.base, "myrepo/tool", "multi")
        self.assertEqual(len(stored["manifests"]), 2)
        self.assertEqual(stored["manifests"][1]["platform"]["architecture"],
                         "arm64")

    def test_03_create_refuses_list_images(self):
        """Test03 an image that is itself a list cannot be a list entry"""
        self.cli.dockerioapi.get_manifest_info.return_value = (
            "sha256:" + "a" * 64, 10,
            "application/vnd.docker.distribution.manifest.list.v2+json",
            {"manifests": []})
        with patch('udocker.cli.Msg'):
            self.assertEqual(self._create("myrepo/tool:multi",
                                          "myrepo/tool:multi"), 1)

    def test_04_annotate(self):
        """Test04 annotate rewrites the platform of a listed manifest"""
        self.cli.dockerioapi.get_manifest_info.return_value = \
            self._image_info("sha256:" + "a" * 64)
        self.cli.dockerioapi.get_image_config.return_value = \
            {"architecture": "arm", "os": "linux"}
        self.assertEqual(self._create("myrepo/tool:multi",
                                      "myrepo/tool:armv7"), 0)
        self.assertEqual(self.cli.do_manifest(self._cmdp(
            "annotate", "myrepo/tool:multi", "myrepo/tool:armv7",
            "--variant=v7", "--os-features=sse4,neon")), 0)
        stored = manifest.load(self.base, "myrepo/tool", "multi")
        platform = stored["manifests"][0]["platform"]
        self.assertEqual(platform["variant"], "v7")
        self.assertEqual(platform["os.features"], ["sse4", "neon"])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(self.cli.do_manifest(self._cmdp(
                "annotate", "myrepo/tool:multi", "myrepo/tool:armv7")), 1)
            self.assertIn("annotation", str(mock_msg.return_value.err.call_args))

    def test_05_inspect_rm(self):
        """Test05 inspect prefers the local list and rm deletes it"""
        self.cli.dockerioapi.get_manifest_info.return_value = \
            self._image_info("sha256:" + "a" * 64)
        self.cli.dockerioapi.get_image_config.return_value = \
            {"architecture": "amd64", "os": "linux"}
        self.assertEqual(self._create("myrepo/tool:multi",
                                      "myrepo/tool:amd64"), 0)
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(self.cli.do_manifest(
                self._cmdp("inspect", "myrepo/tool:multi")), 0)
        self.assertIn("manifests",
                      mock_msg.return_value.out.call_args[0][0])
        self.assertEqual(self.cli.do_manifest(
            self._cmdp("rm", "myrepo/tool:multi")), 0)
        self.assertFalse(os.path.isdir(os.path.join(
            self.base, "manifests", "myrepo", "tool", "multi")))
        with patch('udocker.cli.Msg'):
            self.assertEqual(self.cli.do_manifest(
                self._cmdp("rm", "myrepo/tool:multi")), 1)

    def test_06_push_purge(self):
        """Test06 push uploads the list and --purge removes the local copy"""
        self.cli.dockerioapi.get_manifest_info.return_value = \
            self._image_info("sha256:" + "a" * 64)
        self.cli.dockerioapi.get_image_config.return_value = \
            {"architecture": "amd64", "os": "linux"}
        self.assertEqual(self._create("myrepo/tool:multi",
                                      "myrepo/tool:amd64"), 0)
        self.cli.dockerioapi.push_manifest_list.return_value = True
        self.assertEqual(self.cli.do_manifest(self._cmdp(
            "push", "--purge", "myrepo/tool:multi")), 0)
        self.assertTrue(self.cli.dockerioapi.push_manifest_list.called)
        self.assertFalse(os.path.isdir(os.path.join(
            self.base, "manifests", "myrepo", "tool", "multi")))
        with patch('udocker.cli.Msg'):
            self.assertEqual(self.cli.do_manifest(self._cmdp(
                "push", "myrepo/tool:multi")), 1)

    def test_07_remote_inspect(self):
        """Test07 inspect falls back to the registry for unknown lists"""
        self.cli.dockerioapi.get_manifest.return_value = \
            ({}, {"schemaVersion": 2, "manifests": []})
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(self.cli.do_manifest(
                self._cmdp("inspect", "myrepo/tool:multi")), 0)
        self.assertIn("schemaVersion",
                      mock_msg.return_value.out.call_args[0][0])

    def test_08_invalid_subcommand(self):
        """Test08 an unknown manifest subcommand is an error"""
        with patch('udocker.cli.Msg'):
            self.assertEqual(self.cli.do_manifest(
                self._cmdp("bogus", "x")), 1)


if __name__ == '__main__':
    main()

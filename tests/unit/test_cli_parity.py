#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: docker CLI parity fixes

Covers the drop-in shim (udocker/compat.py) and the command flags that were
added after comparing the real docker CLI with udocker:
create recording run options, start replaying them, ps --last/--latest/--size,
logs --since/--until/--timestamps, images --filter, rmi with several images,
stats/docker JSON output and the docker search record/filter helpers.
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
from udocker import extras
from udocker.tools import container_short_id


class CompatShimTestCase(TestCase):
    """The docker flags rootless udocker cannot honour"""

    def test_01_ignored(self):
        """Test01 harmless docker flags are dropped from the command line"""
        argv, refusal, page = compat.rewrite(
            ["udocker", "run", "--quiet", "--annotation", "a=b", "busybox"])
        self.assertIsNone(refusal)
        self.assertEqual(page, "run")
        self.assertEqual(argv, ["udocker", "run", "busybox"])

    def test_02_ignored_space_value(self):
        """Test02 a space separated value goes with the dropped flag"""
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "run", "--log-driver", "json", "busybox"])
        self.assertIsNone(refusal)
        self.assertEqual(argv, ["udocker", "run", "busybox"])

    def test_03_refused(self):
        """Test03 cgroup and privilege flags are refused explicitly"""
        for flag in ("--privileged", "--cap-add=X"):
            (dummy, refusal, page) = compat.rewrite(
                ["udocker", "run", flag, "busybox"])
            self.assertTrue(refusal, flag)
            self.assertIn(flag.split("=")[0], refusal)
            self.assertEqual(page, "run")

        # --read-only is enforced rootless: R modes via the OCI spec and
        # P/F via a private mount namespace, so it now passes the shim
        (argv, refusal, dummy_page) = compat.rewrite(
            ["udocker", "run", "--read-only", "busybox"])
        self.assertIsNone(refusal)
        self.assertIn("--read-only", argv)

        # --memory is a run-time rlimit now; build stays cgroup-bound and
        # refuses it while update is handled by the update command
        (dummy, refusal, dummy_page) = compat.rewrite(
            ["udocker", "build", "--memory=1g", "busybox"])
        self.assertTrue(refusal)
        self.assertIn("--memory", refusal)
        for page in ("update", "container update"):
            (argv, refusal, dummy_page) = compat.rewrite(
                ["udocker", page, "--memory=1g", "busybox"])
            self.assertIsNone(refusal, page)
            self.assertIn("--memory=1g", argv)

    def test_03b_resource_flags_allowed_for_run(self):
        """Test03b run/update resource flags pass through the shim"""
        for page in ("run", "create", "update"):
            for flag in ("--memory=1g", "--pids-limit=64", "--cpus=1.5",
                         "--cpu-shares=512"):
                argv, refusal, dummy = compat.rewrite(
                    ["udocker", page, flag, "busybox"])
                self.assertIsNone(refusal, (page, flag))
                self.assertIn(flag, argv)

    def test_03c_security_flags(self):
        """Test03c cap-drop and no-new-privileges reach the command line"""
        for flag in ("--cap-drop=ALL", "--cap-drop=chown"):
            argv, refusal, dummy = compat.rewrite(
                ["udocker", "run", flag, "busybox"])
            self.assertIsNone(refusal, flag)
            self.assertIn(flag, argv)

        for flag in ("--security-opt=no-new-privileges",
                     "--security-opt=no-new-privileges:true",
                     "--security-opt=no-new-privileges:false"):
            argv, refusal, dummy = compat.rewrite(
                ["udocker", "run", flag, "busybox"])
            self.assertIsNone(refusal, flag)
            self.assertIn(flag, argv)

        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "run", "--security-opt", "no-new-privileges",
             "busybox"])
        self.assertIsNone(refusal)
        self.assertIn("--security-opt=no-new-privileges", argv)

        # apparmor/seccomp/label are already the rootless default: dropped
        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "run", "--security-opt=seccomp=unconfined",
             "busybox"])
        self.assertIsNone(refusal)
        self.assertNotIn("--security-opt=seccomp=unconfined", argv)

        # a value that would apply a real profile stays an explicit refusal
        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "run", "--security-opt=apparmor=docker-default",
             "busybox"])
        self.assertIn("--security-opt", refusal)

    def test_03d_security_options(self):
        """Test03d capability and security-opt values are normalized"""
        opt = {"capdrop": ["chown", "CAP_KILL", "CAP_CHOWN"],
               "securityopt": ["no-new-privileges",
                               "seccomp=unconfined"]}
        error = UdockerCLI._apply_security_options(opt)
        self.assertEqual(error, "")
        self.assertEqual(opt["capdrop"], ["CAP_CHOWN", "CAP_KILL"])
        self.assertTrue(opt["nonewprivs"])

        opt = {"securityopt": ["no-new-privileges:false"]}
        self.assertEqual(UdockerCLI._apply_security_options(opt), "")
        self.assertFalse(opt["nonewprivs"])

        opt = {"capdrop": ["BOGUS"]}
        error = UdockerCLI._apply_security_options(opt)
        self.assertIn("unknown capability", error)

    def test_03e_namespace_flags(self):
        """Test03e ipc and pid reach the run options, other pages drop them"""
        for flag in ("--ipc=host", "--ipc=private", "--pid=host",
                     "--pid=private", "--uts=host", "--uts=private"):
            argv, refusal, dummy = compat.rewrite(
                ["udocker", "run", flag, "busybox"])
            self.assertIsNone(refusal, flag)
            self.assertIn(flag, argv)

        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "run", "--ipc", "none", "busybox"])
        self.assertIsNone(refusal)
        self.assertIn("--ipc=none", argv)

        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "build", "--ipc=host", "context"])
        self.assertIsNone(refusal)
        self.assertNotIn("--ipc=host", argv)

        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "run", "--ipc=container:web", "busybox"])
        self.assertIn("--ipc", refusal)
        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "build", "--uts=host", "context"])
        self.assertIsNone(refusal)
        self.assertNotIn("--uts=host", argv)
        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "run", "--uts=container:web", "busybox"])
        self.assertIn("--uts", refusal)

    def test_03f_namespace_options(self):
        """Test03f namespace modes are validated and reported"""
        with patch('udocker.cli.Msg') as mock_msg:
            opt = {"ipc": "host", "pid": "private"}
            self.assertEqual(UdockerCLI._apply_namespaces(opt), "")
            self.assertFalse(mock_msg.return_value.out.called)

            self.assertEqual(
                UdockerCLI._apply_namespaces(opt, "R1"), "")
            self.assertFalse(mock_msg.return_value.out.called)

            UdockerCLI._apply_namespaces(opt, "P1")
            warnings = [call[0] for call in mock_msg.return_value.out.call_args_list]
            self.assertTrue(any("--pid is not isolated" in text
                                for call in warnings for text in call))

            mock_msg.return_value.out.reset_mock()
            UdockerCLI._apply_namespaces({"ipc": "shareable"}, "R2")
            calls = mock_msg.return_value.out.call_args_list
            self.assertTrue(any("shareable" in str(call) for call in calls))

        self.assertIn("invalid --ipc",
                      UdockerCLI._apply_namespaces({"ipc": "bogus"}))
        self.assertIn("invalid --pid",
                      UdockerCLI._apply_namespaces({"pid": "container:x"}))
        self.assertIn("invalid --uts",
                      UdockerCLI._apply_namespaces({"uts": "container:x"}))

    def test_03h_uts_options(self):
        """Test03h --uts host is honoured in R and reported in P/F/S"""
        with patch('udocker.cli.Msg') as mock_msg:
            opt = {"uts": "host"}
            self.assertEqual(UdockerCLI._apply_namespaces(opt, "R1"), "")
            self.assertFalse(mock_msg.return_value.out.called)

            UdockerCLI._apply_namespaces({"uts": "private"}, "P1")
            calls = [str(call) for call in
                     mock_msg.return_value.out.call_args_list]
            self.assertTrue(any("--uts is not isolated" in text
                                for text in calls))

            mock_msg.return_value.out.reset_mock()
            opt = {"uts": "host", "hostname": "webhost"}
            self.assertEqual(UdockerCLI._apply_namespaces(opt, "R1"), "")
            self.assertEqual(opt["hostname"], "")
            calls = [str(call) for call in
                     mock_msg.return_value.out.call_args_list]
            self.assertTrue(any("--hostname is ignored" in text
                                for text in calls))

    def test_03g_bandwidth_and_runtime(self):
        """Test03g cpu bandwidth and runtime flags pass the run pages"""
        for page in ("run", "create", "update"):
            for flag in ("--cpu-period=100000", "--cpu-quota=50000"):
                argv, refusal, dummy = compat.rewrite(
                    ["udocker", page, flag, "img"])
                self.assertIsNone(refusal, (page, flag))
                self.assertIn(flag, argv)

        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "run", "--runtime=runc", "img"])
        self.assertIsNone(refusal)
        self.assertIn("--runtime=runc", argv)

        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "build", "--cpu-quota=50000", "ctx"])
        self.assertIn("--cpu-quota", refusal)

    def test_04_allowed_values(self):
        """Test04 host network and uts values pass the shim"""
        for flag in ("--network=host", "--network", "--uts=host"):
            argv, refusal, dummy = compat.rewrite(
                ["udocker", "run", flag, "busybox"]
                if "=" in flag else ["udocker", "run", flag, "host",
                                     "busybox"])
            self.assertIsNone(refusal, flag)
            self.assertNotIn(flag.split("=")[0], argv)

    def test_05_refused_value(self):
        """Test05 a network docker cannot provide rootless is refused"""
        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "run", "--network=overlay", "busybox"])
        self.assertIn("--network", refusal)

    def test_06_group_pages(self):
        """Test06 group syntax pages are handled too"""
        argv, refusal, page = compat.rewrite(
            ["udocker", "container", "run", "--quiet", "img"])
        self.assertIsNone(refusal)
        self.assertEqual(page, "container run")
        self.assertEqual(argv, ["udocker", "container", "run", "img"])
        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "container", "run", "--memory", "1g", "img"])
        self.assertIsNone(refusal)

    def test_07_end_of_options(self):
        """Test07 everything after -- belongs to the container command"""
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "run", "busybox", "--", "--memory=1g"])
        self.assertIsNone(refusal)
        self.assertEqual(argv[-2:], ["--", "--memory=1g"])
        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "run", "--", "--memory=1g"])
        self.assertIsNone(refusal)

    def test_08_short_options(self):
        """Test08 docker short options map to their long counterpart"""
        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "run", "-m", "1g", "busybox"])
        self.assertIsNone(refusal)
        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "run", "-c", "512", "busybox"])
        self.assertIsNone(refusal)
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "build", "-m", "1g", "."])
        self.assertIn("--memory", refusal)
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "run", "-q", "-a", "stdout", "busybox"])
        self.assertIsNone(refusal)
        self.assertEqual(argv, ["udocker", "run", "busybox"])

    def test_08b_hostname_short_option(self):
        """Test08b run -h sets the hostname like --hostname"""
        for argv in (["udocker", "run", "-h", "webhost", "busybox"],
                     ["udocker", "run", "-h=webhost", "busybox"],
                     ["udocker", "run", "--hostname", "webhost", "busybox"],
                     ["udocker", "run", "--hostname=webhost", "busybox"]):
            rewritten, refusal, dummy = compat.rewrite(argv)
            self.assertIsNone(refusal, argv)
            cmdp = CmdParser()
            cmdp.parse(rewritten)
            holder = Mock()
            holder.opt = {}
            UdockerCLI._get_run_options(None, cmdp, holder)
            self.assertEqual(holder.opt.get("hostname"), "webhost", argv)
            self.assertEqual(cmdp.get("P1"), "busybox", argv)
            self.assertEqual(cmdp.missing_options(), [], argv)


    def test_09_attach_flags(self):
        """Test09 attach keeps the flags udocker implements"""
        argv, refusal, page = compat.rewrite(
            ["udocker", "attach", "--sig-proxy=false",
             "--detach-keys=ctrl-a", "--no-stdin", "web"])
        self.assertIsNone(refusal)
        self.assertEqual(page, "attach")
        self.assertEqual(argv, ["udocker", "attach", "--sig-proxy=false",
                                "--detach-keys=ctrl-a", "--no-stdin", "web"])
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "attach", "--sig-proxy", "web"])
        self.assertIsNone(refusal)
        self.assertEqual(argv, ["udocker", "attach", "web"])
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "container", "attach", "--no-stdin", "web"])
        self.assertIsNone(refusal)
        self.assertEqual(argv, ["udocker", "container", "attach",
                                "--no-stdin", "web"])

    def test_03i_init_and_exec_privileged_refused(self):
        """Test03i an init binary and exec privileges are refused, not dropped"""
        argv, refusal, page = compat.rewrite(
            ["udocker", "run", "--init", "busybox"])
        self.assertTrue(refusal)
        self.assertIn("init process", refusal)
        self.assertEqual(page, "run")

        argv, refusal, page = compat.rewrite(
            ["udocker", "exec", "--privileged", "web", "sh"])
        self.assertTrue(refusal)
        self.assertIn("privileges", refusal)
        self.assertEqual(page, "exec")

    def test_10_sig_proxy_boolean(self):
        """Test10 --sig-proxy is a boolean and never eats the image name"""
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "run", "--sig-proxy", "busybox"])
        self.assertIsNone(refusal)
        self.assertEqual(argv, ["udocker", "run", "busybox"])
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "run", "--sig-proxy=false", "busybox"])
        self.assertIsNone(refusal)
        self.assertEqual(argv, ["udocker", "run", "busybox"])

    def test_11_start_attach_flags(self):
        """Test11 start keeps -a/-i/--detach-keys for the attach path"""
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "start", "-a", "-i", "--detach-keys=ctrl-a", "web"])
        self.assertIsNone(refusal)
        self.assertEqual(argv, ["udocker", "start", "-a", "-i",
                                "--detach-keys=ctrl-a", "web"])

    def test_12_network_values(self):
        """Test12 --network none/host reach the engine, other values refused"""
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "run", "--network=none", "busybox"])
        self.assertIsNone(refusal)
        self.assertIn("--network=none", argv)
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "run", "--network", "host", "busybox"])
        self.assertIsNone(refusal)
        self.assertIn("--network=host", argv)
        (dummy, refusal, dummy2) = compat.rewrite(
            ["udocker", "run", "--network=overlay", "busybox"])
        self.assertIn("--network", refusal)


    def test_13_shm_size_passthrough(self):
        """Test13 --shm-size reaches the run parser instead of being dropped"""
        argv, refusal, dummy = compat.rewrite(
            ["udocker", "run", "--shm-size=64m", "busybox"])
        self.assertIsNone(refusal)
        self.assertIn("--shm-size=64m", argv)
        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "create", "--shm-size", "1g", "busybox"])
        self.assertIsNone(refusal)
        self.assertIn("--shm-size", argv)
        self.assertIn("1g", argv)


    def test_14_page_refusals(self):
        """Test14 daemon and root only options are refused with a reason"""
        cases = (
            (["udocker", "network", "create", "--driver", "bridge", "n"],
             "network create", "--driver", "network namespace"),
            (["udocker", "network", "connect", "--alias", "a", "c", "n"],
             "network connect", "--alias", "network namespace"),
            (["udocker", "network", "prune", "--filter", "label=x"],
             "network prune", "--filter", "filters"),
            (["udocker", "volume", "create", "--scope", "global", "v"],
             "volume create", "--scope", "swarm"),
            (["udocker", "volume", "create", "-o", "type=nfs", "v"],
             "volume create", "-o", "driver options"),
            (["udocker", "volume", "ls", "--cluster"], "volume ls",
             "--cluster", "swarm"),
            (["udocker", "volume", "ls", "--filter", "dangling=true"],
             "volume ls", "--filter", "filters"),
            (["udocker", "volume", "ls", "-f", "dangling=true"],
             "volume ls", "-f", "filters"),
            (["udocker", "volume", "prune", "--filter", "label=x"],
             "volume prune", "--filter", "filters"),
            (["udocker", "volume", "update", "--availability", "active", "v"],
             "volume update", "--availability", "cluster"),
        )
        for (argv, page, flag, reason) in cases:
            (dummy, refusal, found_page) = compat.rewrite(argv)
            self.assertTrue(refusal, argv)
            self.assertIn(flag, refusal)
            self.assertIn(reason, refusal)
            self.assertEqual(found_page, page)
        self.assertEqual(compat.policy("network create", "--driver"),
                         "refused")
        # --gpus is a real run option now: it reaches the run parser and the
        # CLI maps it onto the nvidia mode, so it is no longer a page refusal
        for argv in (["udocker", "run", "--gpus", "all", "busybox"],
                     ["udocker", "create", "--gpus=all", "busybox"]):
            (result, refusal, dummy) = compat.rewrite(argv)
            self.assertIsNone(refusal, argv)
            self.assertIn("--gpus", " ".join(result), argv)
        self.assertEqual(compat.policy("run", "--gpus"), "supported")
        self.assertEqual(compat.refusal_reason("--gpus"), "")

    def test_15_page_ignored(self):
        """Test15 display only options are dropped on their pages"""
        for argv, dropped in (
                (["udocker", "network", "ls", "--no-trunc"], "--no-trunc"),
                (["udocker", "network", "inspect", "--verbose", "host"],
                 "--verbose")):
            (result, refusal, dummy) = compat.rewrite(argv)
            self.assertIsNone(refusal, argv)
            self.assertNotIn(dropped, result)


class CreateReplayTestCase(TestCase):
    """docker create accepts the run flags and start replays them"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)

    def _cli(self):
        localrepo = Mock()
        localrepo.topdir = "/home/user"
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            return UdockerCLI(localrepo)

    def test_01_create_records_run_flags(self):
        """Test01 create --name/-v records a replayable run command line"""
        container_dir = os.path.join(self.base, "containers", "CID")
        os.makedirs(container_dir)
        cli = self._cli()
        cli.localrepo.get_container_id.return_value = None
        cli.localrepo.cd_container.return_value = container_dir
        cli.localrepo.set_container_name.return_value = True
        cmdp = CmdParser()
        cmdp.parse(["udocker", "create", "--name=web", "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "-v", "/tmp:/data", "--label", "a=b", "busybox"])
        argv = ["udocker", "create", "--name=web", "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "-v", "/tmp:/data", "--label", "a=b", "busybox"]
        with patch('udocker.cli.Msg'), \
                patch.object(cli, "_create", return_value="CID"), \
                patch.object(sys, "argv", argv):
            self.assertEqual(cli.do_create(cmdp), 0)
        with open(os.path.join(container_dir, "create.json")) as handle:
            recorded = json.load(handle)
        self.assertEqual(recorded["image"], "busybox")
        replay = recorded["argv"]
        self.assertIn("run", replay)
        self.assertIn("CID", replay)
        self.assertIn("/tmp:/data", replay)
        self.assertIn("--read-only", replay)
        self.assertIn("--cap-drop=ALL", replay)
        self.assertIn("--security-opt=no-new-privileges", replay)
        self.assertNotIn("--name=web", replay)
        self.assertEqual(replay[-1], "CID")

    def test_02_start_replays(self):
        """Test02 start spawns the recorded create command line"""
        container_dir = os.path.join(self.base, "containers", "CID")
        os.makedirs(container_dir)
        cli = self._cli()
        cli.localrepo.cd_container.return_value = container_dir
        cmdp = CmdParser()
        cmdp.parse(["udocker", "start", "CID"])
        replay = ["run", "CID"]
        with patch('udocker.cli.Msg'), \
                patch.object(cli, "_resolve_container", return_value="CID"), \
                patch.object(cli, "_created_argv", return_value=replay), \
                patch.object(cli, "_is_runc_mode", return_value=False), \
                patch('udocker.cli.supervisor.is_running',
                      return_value=False), \
                patch('udocker.cli.supervisor.read_conf',
                      return_value={"argv": []}), \
                patch('udocker.cli.supervisor.read_state',
                      return_value={"status": "exited"}), \
                patch('udocker.cli.supervisor.clear_stopped'), \
                patch('udocker.cli.supervisor.spawn',
                      return_value=True) as spawn:
            self.assertEqual(cli.do_start(cmdp), 0)
        self.assertEqual(spawn.call_args[0][2],
                         ["run", "--apply-update", "CID"])


class DockerCommandFlagsTestCase(TestCase):
    """docker long option spellings and docker-shaped outputs"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)

    def _cli(self):
        localrepo = Mock()
        localrepo.topdir = "/home/user"
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            return UdockerCLI(localrepo)

    def test_01_ps_last_latest_size(self):
        """Test01 ps --last/--latest/--size behave like docker"""
        containers = []
        for (index, container_id) in enumerate(("a1", "b2", "c3")):
            container_dir = os.path.join(self.base, container_id)
            os.makedirs(os.path.join(container_dir, "ROOT"))
            with open(os.path.join(container_dir, "state.json"), "w") as fd:
                json.dump({"status": "exited", "exitcode": 0}, fd)
            with open(os.path.join(container_dir, "container.json"), "w") as fd:
                json.dump({"config": {"Cmd": ["true"]}}, fd)
            os.utime(os.path.join(container_dir, "container.json"),
                     (1000 + index, 1000 + index))
            containers.append((container_id, "busybox:latest", []))
        cli = self._cli()
        cli.localrepo.get_containers_list.return_value = containers
        cli.localrepo.cd_container.side_effect = \
            lambda cid: os.path.join(self.base, cid)
        cli.localrepo.isprotected_container.return_value = False
        cli.localrepo.iswriteable_container.return_value = 1
        cli.localrepo.get_size.return_value = 1

        def run(*args):
            cmdp = CmdParser()
            cmdp.parse(["udocker", "ps"] + list(args))
            with patch('udocker.cli.Msg') as mock_msg, \
                    patch('udocker.cli.ExecutionMode'), \
                    patch('udocker.cli.ContainerStructure'), \
                    patch('udocker.supervisor.reconcile'):
                self.assertEqual(cli.do_ps(cmdp), 0)
            return [str(call.args[0]) for call in
                    mock_msg.return_value.out.call_args_list]

        out = " ".join(run("-a", "--last", "1"))
        self.assertIn(container_short_id("c3"), out)
        self.assertNotIn(container_short_id("a1"), out)
        out = " ".join(run("-a", "--latest"))
        self.assertIn(container_short_id("c3"), out)
        self.assertNotIn(container_short_id("b2"), out)
        out = " ".join(run("-a", "--size"))
        self.assertIn("SIZE", out)

    def test_02_logs_flags(self):
        """Test02 logs passes --since/--until/--timestamps to the supervisor"""
        cli = self._cli()
        cmdp = CmdParser()
        cmdp.parse(["udocker", "logs", "--since", "1h", "--until=2h",
                    "--timestamps", "CID"])
        with patch('udocker.cli.Msg'), \
                patch.object(cli, "_resolve_container", return_value="CID"), \
                patch('udocker.cli.supervisor.logs',
                      return_value=0) as logs:
            self.assertEqual(cli.do_logs(cmdp), 0)
        args = logs.call_args[0]
        self.assertTrue(args[4])
        self.assertTrue(args[5])
        self.assertIsNotNone(args[3])

    def test_03_images_filter(self):
        """Test03 images --filter reference= works like docker"""
        cli = self._cli()
        rows = [{"repository": "busybox", "tag": "latest"},
                {"repository": "ubuntu", "tag": "24.04"}]
        selected = cli._filter_image_rows(rows, ["reference=ubuntu*"])
        self.assertEqual([row["repository"] for row in selected], ["ubuntu"])
        selected = cli._filter_image_rows(rows, ["dangling=false"])
        self.assertEqual(len(selected), 2)

    def test_04_stats_json(self):
        """Test04 stats --format json prints one docker record per line"""
        records = [("cid123456789", "web", "1.00%", "1MiB / 2MiB", "50.00%",
                    "3")]
        with patch('udocker.extras.Msg') as mock_msg:
            self.assertEqual(extras.print_stats_records(records, "json"), 0)
        line = mock_msg.return_value.out.call_args_list[0].args[0]
        record = json.loads(line)
        self.assertEqual(record["Container"], "cid123456789")
        self.assertEqual(record["Name"], "web")
        self.assertEqual(record["PIDs"], "3")

    def test_05_rmi_multiple(self):
        """Test05 rmi removes every image given on the command line"""
        cli = self._cli()
        cmdp = CmdParser()
        cmdp.parse(["udocker", "rmi", "-f", "one:1", "two:2"])
        with patch.object(cli, "_rmi_one", return_value=0) as rmi_one:
            self.assertEqual(cli.do_rmi(cmdp), 0)
        self.assertEqual([call.args[0] for call in rmi_one.call_args_list],
                         ["one:1", "two:2"])
        self.assertTrue(rmi_one.call_args_list[0].args[1])

    def test_06_search_records(self):
        """Test06 search records and --filter is-official/stars"""
        page = {"results": [
            {"name": "busybox", "star_count": 100, "is_official": True,
             "description": "tiny"},
            {"name": "someone/busybox", "star_count": 5,
             "is_official": False, "description": "fork"},
        ]}
        records = UdockerCLI._search_records(page)
        self.assertEqual(records[0]["Name"], "busybox")
        self.assertEqual(records[0]["IsOfficial"], "true")
        selected = [record for record in records
                    if UdockerCLI._search_match(record, ["is-official=true"])]
        self.assertEqual(len(selected), 1)
        selected = [record for record in records
                    if UdockerCLI._search_match(record, ["stars=10"])]
        self.assertEqual(selected[0]["Name"], "busybox")

    def test_07_export_output(self):
        """Test07 export --output=<file> takes the file as option value"""
        cli = self._cli()
        cmdp = CmdParser()
        target = os.path.join(self.base, "out.tar")
        cmdp.parse(["udocker", "export", "--output=" + target, "CID"])
        cli.localrepo.get_container_id.return_value = "CID"
        with patch('udocker.cli.Msg') as mock_msg, \
                patch('udocker.cli.ContainerStructure') as structure:
            structure.return_value.export_tofile.return_value = True
            self.assertEqual(cli.do_export(cmdp), 0)
        self.assertEqual(
            structure.return_value.export_tofile.call_args[0][0], target)
        self.assertFalse(mock_msg.return_value.err.called)


if __name__ == '__main__':
    main()

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: network ls filters, quiet output and daemon errors
"""

import json
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker import compat
from udocker.cli import UdockerCLI
from udocker.cmdparser import CmdParser
from udocker.config import Config


class NetworkFilterTestCase(TestCase):
    """docker network ls option surface on the host/none stub"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"

    @staticmethod
    def _cli():
        localrepo = Mock()
        localrepo.topdir = "/home/user"
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            return UdockerCLI(localrepo)

    def _run(self, *args):
        cli = self._cli()
        cmdp = CmdParser()
        cmdp.parse(["udocker", "network"] + list(args))
        with patch('udocker.cli.Msg') as mock_msg:
            status = cli.do_network(cmdp)
        out = [str(call.args[0]) for call in
               mock_msg.return_value.out.call_args_list]
        err = [str(call.args[0]) for call in
               mock_msg.return_value.err.call_args_list]
        return status, out, err

    @staticmethod
    def _names(out):
        return [line.split()[1] for line in out[1:]]

    def test_01_ls_table(self):
        """Test01 ls keeps the header followed by host and none"""
        status, out, err = self._run("ls")
        self.assertEqual(status, 0)
        self.assertEqual(err, [])
        self.assertEqual(out[0].split(), ["NETWORK", "ID", "NAME", "DRIVER",
                                          "SCOPE"])
        self.assertEqual(self._names(out), ["host", "none"])

    def test_02_name_filter(self):
        """Test02 name is a substring filter, so ost and host both match"""
        status, out, dummy = self._run("ls", "--filter", "name=host")
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host"])
        status, out, dummy = self._run("ls", "-f", "name=ost")
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host"])
        status, out, dummy = self._run("ls", "--filter=name=zzz")
        self.assertEqual(status, 0)
        self.assertEqual(out[1:], [])
        self.assertEqual(out[0].split()[:2], ["NETWORK", "ID"])

    def test_03_scalar_filters(self):
        """Test03 driver, scope, type and dangling filters"""
        status, out, dummy = self._run("ls", "--filter", "type=builtin")
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host", "none"])
        status, out, dummy = self._run("ls", "--filter", "driver=host")
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host"])
        status, out, dummy = self._run("ls", "--filter", "scope=local")
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host", "none"])
        status, out, dummy = self._run("ls", "--filter", "dangling=true")
        self.assertEqual(status, 0)
        self.assertEqual(out[1:], [])
        status, out, dummy = self._run("ls", "--filter", "dangling=false")
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host", "none"])

    def test_04_id_prefix(self):
        """Test04 id matches a prefix of the 12 hex network id"""
        dummy, out, dummy = self._run("ls", "-q")
        host_id = out[0]
        status, out, dummy = self._run("ls", "--filter",
                                       "id=" + host_id[:3])
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host"])
        status, out, dummy = self._run("ls", "--filter", "id=" + host_id)
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host"])

    def test_05_quiet(self):
        """Test05 -q prints only the ids and composes with filters"""
        status, out, dummy = self._run("ls", "-q")
        self.assertEqual(status, 0)
        self.assertEqual(len(out), 2)
        for network_id in out:
            self.assertRegex(network_id, r"^[0-9a-f]{12}$")
        status, out, dummy = self._run("ls", "-q", "-f", "name=host")
        self.assertEqual(status, 0)
        self.assertEqual(len(out), 1)
        self.assertRegex(out[0], r"^[0-9a-f]{12}$")

    def test_06_daemon_errors(self):
        """Test06 unknown key and malformed filter fail like the daemon"""
        status, out, err = self._run("ls", "--filter", "bad=1")
        self.assertEqual(status, 1)
        self.assertEqual(out, [])
        self.assertEqual(err, ["Error response from daemon: "
                               "invalid filter 'bad'"])
        status, dummy, err = self._run("ls", "--filter", "name")
        self.assertEqual(status, 1)
        self.assertEqual(err, ["Error response from daemon: "
                               "invalid filter 'name'"])
        status, dummy, err = self._run("ls", "--filter", "name=")
        self.assertEqual(status, 1)
        self.assertEqual(err, ["Error response from daemon: "
                               "invalid filter 'name'"])

    def test_07_filters_combine(self):
        """Test07 repeated keys are OR, different keys are AND"""
        status, out, dummy = self._run("ls", "-f", "type=builtin",
                                       "-f", "name=host")
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host"])
        status, out, dummy = self._run("ls", "--filter", "driver=host",
                                       "--filter", "scope=local")
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host"])
        status, out, dummy = self._run("ls", "-f", "name=none",
                                       "-f", "name=host")
        self.assertEqual(status, 0)
        self.assertEqual(self._names(out), ["host", "none"])

    def test_08_json_filtered(self):
        """Test08 filters also narrow the json and template output"""
        status, out, dummy = self._run("ls", "--format", "json",
                                       "--filter", "name=host")
        self.assertEqual(status, 0)
        self.assertEqual(len(out), 1)
        self.assertEqual(json.loads(out[0])["Name"], "host")
        status, out, dummy = self._run("ls", "--format=json",
                                       "--filter", "type=builtin")
        self.assertEqual(status, 0)
        self.assertEqual([json.loads(line)["Name"] for line in out],
                         ["host", "none"])

    def test_09_inspect_template_untouched(self):
        """Test09 inspect keeps -f/--format as its template option"""
        status, out, dummy = self._run("inspect", "-f", "{{.Name}}", "host")
        self.assertEqual(status, 0)
        self.assertEqual(out, ["host"])
        status, out, dummy = self._run("inspect", "--format",
                                       "{{.Driver}}", "none")
        self.assertEqual(status, 0)
        self.assertEqual(out, ["null"])

    def test_10_compat_rewrite_reaches_do_network(self):
        """Test10 the docker shim passes network ls filters through"""
        cases = (
            (["-f", "name=host"], ["host"]),
            (["--filter", "driver=host"], ["host"]),
            (["--filter=name=none"], ["none"]),
        )
        for (args, expected) in cases:
            argv = ["udocker", "network", "ls"] + args
            rewritten, refusal, page = compat.rewrite(argv)
            self.assertIsNone(refusal, argv)
            self.assertEqual(page, "network ls")
            self.assertEqual(rewritten, argv)
            cli = self._cli()
            cmdp = CmdParser()
            cmdp.parse(rewritten)
            with patch('udocker.cli.Msg') as mock_msg:
                status = cli.do_network(cmdp)
            self.assertEqual(status, 0, argv)
            out = [str(call.args[0]) for call in
                   mock_msg.return_value.out.call_args_list]
            self.assertEqual(self._names(out), expected, argv)

    def test_11_unknown_flags(self):
        """Test11 unknown flags print docker's block and exit 125"""
        status, out, err = self._run("ls", "--bogus")
        self.assertEqual(status, 125)
        self.assertEqual(out, [])
        self.assertEqual(len(err), 1)
        self.assertIn("unknown flag: --bogus", err[0])
        self.assertIn("Usage:  udocker network ls [OPTIONS]", err[0])
        status, out, err = self._run("inspect", "--bogus", "host")
        self.assertEqual(status, 125)
        self.assertEqual(out, [])
        self.assertIn("unknown flag: --bogus", err[0])
        self.assertIn("Usage:  udocker network inspect [OPTIONS]", err[0])
        self.assertNotIn("requires a name", err[0])


if __name__ == "__main__":
    main()

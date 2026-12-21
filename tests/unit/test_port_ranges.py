#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: --publish port ranges and IPv6 bind addresses
"""

import json
import os
import shutil
import socket
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker.cli import UdockerCLI, _docker_ports
from udocker.config import Config
from udocker.container.localrepo import LocalRepository
from udocker.engine.base import ExecutionEngineCommon
from udocker.utils.portforward import PortForwarder
from udocker.utils.portforward import expand_port_spec
from udocker.utils.portforward import parse_port_spec


class ExpandPortSpecTestCase(TestCase):
    """expand_port_spec contract: tuples, malformed [] and range errors"""

    def test_01_equal_ranges(self):
        """Test01 equal sized host and container ranges expand one to one"""
        self.assertEqual(expand_port_spec("8000-8002:8000-8002"),
                         [("", "8000", "8000", "tcp"),
                          ("", "8001", "8001", "tcp"),
                          ("", "8002", "8002", "tcp")])
        self.assertEqual(expand_port_spec("8000-8001:9000-9001"),
                         [("", "8000", "9000", "tcp"),
                          ("", "8001", "9001", "tcp")])

    def test_02_range_mismatch(self):
        """Test02 a host range needs an equally sized container range"""
        with self.assertRaises(ValueError) as raised:
            expand_port_spec("8000-8010:80")
        self.assertEqual(
            str(raised.exception),
            "invalid ranges specified for container and host Ports:"
            " 80 and 8000-8010")
        with self.assertRaises(ValueError):
            expand_port_spec("80:8000-8010")

    def test_03_reversed_and_bounds(self):
        """Test03 reversed and out of range port ranges are errors"""
        for spec in ("8010-8000:8010-8000", "0-10:0-10",
                     "65535-65536:65535-65536"):
            with self.assertRaises(ValueError):
                expand_port_spec(spec)

    def test_04_ipv6_forms(self):
        """Test04 bracketed IPv6 addresses are expanded without brackets"""
        self.assertEqual(expand_port_spec("[::1]:8080:80"),
                         [("::1", "8080", "80", "tcp")])
        self.assertEqual(expand_port_spec("[::]:8080:80"),
                         [("::", "8080", "80", "tcp")])
        self.assertEqual(
            expand_port_spec("[::1]:8000-8001:8000-8001"),
            [("::1", "8000", "8000", "tcp"),
             ("::1", "8001", "8001", "tcp")])
        self.assertEqual(expand_port_spec("[::1]::8080"),
                         [("::1", "", "8080", "tcp")])

    def test_05_proto_suffix(self):
        """Test05 the protocol suffix survives the expansion"""
        self.assertEqual(expand_port_spec("8080:80/TCP"),
                         [("", "8080", "80", "tcp")])
        self.assertEqual(expand_port_spec("8000-8000:80-80/udp"),
                         [("", "8000", "80", "udp")])

    def test_06_single_and_missing_host(self):
        """Test06 single ports, missing host and missing host ranges"""
        self.assertEqual(expand_port_spec("8080:80"),
                         [("", "8080", "80", "tcp")])
        self.assertEqual(expand_port_spec("127.0.0.1:8080:80"),
                         [("127.0.0.1", "8080", "80", "tcp")])
        self.assertEqual(expand_port_spec("65535:65535"),
                         [("", "65535", "65535", "tcp")])
        self.assertEqual(expand_port_spec("80"), [("", "", "80", "tcp")])
        self.assertEqual(expand_port_spec("8000-8001"),
                         [("", "", "8000", "tcp"),
                          ("", "", "8001", "tcp")])

    def test_07_malformed(self):
        """Test07 malformed specifications return an empty list"""
        for spec in ("", "abc", "1:2:3:4", "[::1:8080:80",
                     "8000-8010-8020:8000", "70000:80", "8080:", "[::1]"):
            self.assertEqual(expand_port_spec(spec), [])

    def test_08_parse_port_spec_single_only(self):
        """Test08 parse_port_spec accepts a single IPv6 mapping, not ranges"""
        self.assertEqual(parse_port_spec("[::1]:8080:80"),
                         ("::1", "8080", "80", "tcp"))
        self.assertIsNone(parse_port_spec("[::1]:8000-8001:8000-8001"))
        self.assertIsNone(parse_port_spec("8000-8001:8000-8001"))


class ApplyPublishTestCase(TestCase):
    """_apply_publish expands ranges once for every consumer"""

    def test_01_range_expansion_f_mode(self):
        """Test01 a range becomes single mappings in F mode"""
        opt = {"portsmap": ["8000-8010:8000-8010"]}
        self.assertEqual(UdockerCLI._apply_publish(opt, "F1"), "")
        self.assertEqual(len(opt["portsmap"]), 11)
        self.assertEqual(opt["portsmap"][0], "8000:8000")
        self.assertEqual(opt["portsmap"][-1], "8010:8010")

    def test_02_range_expansion_p_mode(self):
        """Test02 a range without an address is PRoot compatible in P mode"""
        opt = {"portsmap": ["8000-8001:8000-8001"]}
        self.assertEqual(UdockerCLI._apply_publish(opt, "P1"), "")
        self.assertEqual(opt["portsmap"], ["8000:8000", "8001:8001"])

    def test_03_address_refused_in_p_mode(self):
        """Test03 an IPv6 range with an address fails the whole publish in P"""
        spec = "[::1]:8000-8001:8000-8001"
        opt = {"portsmap": [spec]}
        error = UdockerCLI._apply_publish(opt, "P1")
        self.assertIn("PRoot", error)
        self.assertEqual(opt["portsmap"], [spec])

    def test_04_ipv6_range_in_f_mode(self):
        """Test04 an IPv6 range keeps the brackets in the stored mappings"""
        opt = {"portsmap": ["[::1]:8000-8001:8000-8001"]}
        self.assertEqual(UdockerCLI._apply_publish(opt, "F1"), "")
        self.assertEqual(opt["portsmap"],
                         ["[::1]:8000:8000", "[::1]:8001:8001"])

    def test_05_missing_host_range_allocates_ports(self):
        """Test05 a hostless container range gets one free port per port"""
        opt = {"portsmap": ["8000-8001"]}
        with patch.object(UdockerCLI, '_free_tcp_port',
                          side_effect=[49153, 49153, 49154]):
            self.assertEqual(UdockerCLI._apply_publish(opt, "F1"), "")
        self.assertEqual(opt["portsmap"], ["49153:8000", "49154:8001"])

    def test_06_mismatch_reported(self):
        """Test06 the docker range size error reaches the caller"""
        opt = {"portsmap": ["8000-8010:80"]}
        self.assertEqual(
            UdockerCLI._apply_publish(opt, "R1"),
            "invalid ranges specified for container and host Ports:"
            " 80 and 8000-8010")

    def test_07_duplicate_mappings_deduplicated(self):
        """Test07 the same mapping twice is stored once"""
        opt = {"portsmap": ["18080:18080", "18080:18080"]}
        self.assertEqual(UdockerCLI._apply_publish(opt, "F1"), "")
        self.assertEqual(opt["portsmap"], ["18080:18080"])


class DockerPortsAndInspectTestCase(TestCase):
    """docker ps PORTS strings and inspect port bindings"""

    def test_01_docker_ports_strings(self):
        """Test01 PORTS column formats plain, address, IPv6 and ranges"""
        self.assertEqual(_docker_ports(["8080:8080"]),
                         "0.0.0.0:8080->8080/tcp")
        self.assertEqual(_docker_ports(["127.0.0.1:9090:9090/tcp"]),
                         "127.0.0.1:9090->9090/tcp")
        self.assertEqual(_docker_ports(["[::1]:8080:80"]),
                         "[::1]:8080->80/tcp")
        self.assertEqual(_docker_ports(["8000:8000", "8001:8001"]),
                         "0.0.0.0:8000->8000/tcp,"
                         " 0.0.0.0:8001->8001/tcp")

    def test_02_inspect_ipv6_port_bindings(self):
        """Test02 inspect reports the bare IPv6 HostIp and HostPort"""
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base)
        repo = LocalRepository(base)
        self.assertTrue(repo.create_repo())
        cid = "cafe1234-0000-0000-0000-000000000000"
        container_dir = os.path.join(base, "containers", cid)
        os.makedirs(os.path.join(container_dir, "ROOT"))
        with open(os.path.join(container_dir, "container.json"), "w") as fh:
            json.dump({"config": {"Cmd": ["sh"]}}, fh)
        with open(os.path.join(container_dir, "state.json"), "w") as fh:
            json.dump({"status": "exited", "exitcode": 0,
                       "ports": ["[::1]:8080:80"]}, fh)
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            cli = UdockerCLI(repo)
        data = cli._inspect_container(cid)
        bindings = {"80/tcp": [{"HostIp": "::1", "HostPort": "8080"}]}
        self.assertEqual(data["HostConfig"]["PortBindings"], bindings)
        self.assertEqual(data["NetworkSettings"]["Ports"], bindings)


class PortForwarderIPv6TestCase(TestCase):
    """IPv6 listeners and the forwarder argument contract"""

    def test_01_binds_ipv6_loopback(self):
        """Test01 add() binds an IPv6 address and sets IPV6_V6ONLY"""
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            probe.bind(("::1", 0))
            host_port = probe.getsockname()[1]
        except OSError:
            self.skipTest("IPv6 loopback is not available")
        finally:
            probe.close()
        forwarder = PortForwarder()
        self.addCleanup(forwarder.stop)
        self.assertTrue(forwarder.add(host_port, 80, "::1"))
        listener = forwarder._listeners[0]
        self.assertEqual(listener.family, socket.AF_INET6)
        self.assertEqual(listener.getsockname()[0], "::1")

    def test_02_start_forwarder_passes_bare_address(self):
        """Test02 a stored bracketed mapping reaches add() as a bare address"""
        engine = Mock()
        engine.opt = {"portsmap": ["[::1]:8123:8080"]}
        exec_mode = Mock()
        exec_mode.get_mode.return_value = "F3"
        with patch('udocker.cli.PortForwarder') as forwarder:
            result = UdockerCLI._start_port_forwarder(engine, exec_mode)
        self.assertIs(result, forwarder.return_value)
        forwarder.return_value.add.assert_called_with("8123", "8080", "::1")
        self.assertTrue(forwarder.return_value.start.called)


class EnginePortsMapTestCase(TestCase):
    """the engine indexes single mappings, including IPv6 ones"""

    def test_01_get_portsmap_bracketed_ipv6(self):
        """Test01 a bracketed IPv6 mapping is indexed by container and host"""
        engine = ExecutionEngineCommon.__new__(ExecutionEngineCommon)
        engine.opt = {"portsmap": ["[::1]:8080:80", "8082:82"]}
        self.assertEqual(engine._get_portsmap(), {80: 8080, 82: 8082})
        self.assertEqual(engine._get_portsmap(False), {8080: 80, 8082: 82})


if __name__ == "__main__":
    main()

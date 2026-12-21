#!/usr/bin/env python

# -*- coding: utf-8 -*-
"""
udocker unit tests: CmdParser
"""

from unittest import TestCase, main
from udocker.cmdparser import CmdParser
import collections

collections.Callable = collections.abc.Callable


class CmdParserTestCase(TestCase):
    """Test CmdParserTestCase() command line interface."""

    def test_01__init(self):
        """Test01 CmdParser() Constructor."""
        cmdp = CmdParser()
        self.assertEqual(cmdp._argv, "")
        self.assertIsInstance(cmdp._argv_split, dict)
        self.assertIsInstance(cmdp._argv_consumed_options, dict)
        self.assertIsInstance(cmdp._argv_consumed_params, dict)
        self.assertEqual(cmdp._argv_split['CMD'], "")
        self.assertEqual(cmdp._argv_split['GEN_OPT'], [])
        self.assertEqual(cmdp._argv_split['CMD_OPT'], [])
        self.assertEqual(cmdp._argv_consumed_options['GEN_OPT'], [])
        self.assertEqual(cmdp._argv_consumed_options['CMD_OPT'], [])
        self.assertEqual(cmdp._argv_consumed_params['GEN_OPT'], [])
        self.assertEqual(cmdp._argv_consumed_params['CMD_OPT'], [])

    def test_02_parse(self):
        """Test02 CmdParser().parse()."""
        cmdp = CmdParser()
        argv = ["udocker", "run", "--bindhome", "--hostauth", "--hostenv",
                "-v", "/sys", "-v", "/proc", "-v", "/var/run", "-v", "/dev",
                "--user=jorge", "--dri", "myfed", "firefox"]
        status = cmdp.parse(argv)
        self.assertTrue(status)

        argv = ""
        status = cmdp.parse(argv)
        self.assertFalse(status)

    def test_03_missing_options(self):
        """Test03 CmdParser().missing_options()."""
        cmdp = CmdParser()
        argv = ["udocker", "run", "--bindhome", "--hostauth", "--hostenv",
                "-v", "/sys", "-v", "/proc", "-v", "/var/run", "-v", "/dev",
                "--user=jorge", "--dri", "myfed", "firefox"]
        cmdp.parse(argv)
        out = cmdp.missing_options()
        self.assertIsInstance(out, list)

    def test_04_get(self):
        """Test04 CmdParser().get()."""
        argv = ["udocker", "--debug", "run", "--bindhome", "--hostauth",
                "--hostenv", "-v", "/sys", "-v", "/proc", "-v",
                "/var/run", "-v", "/dev", "--user=jorge", "--dri",
                "myfed", "firefox"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        out = cmdp.get("xyz")
        self.assertIsNone(out)

        argv = ["udocker", "--debug", "run", "--bindhome",
                "-v", "/sys", "--user=jorge", "--dri", "myfed", "firefox"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        out = cmdp.get("--debug", "GEN_OPT", True)
        self.assertTrue(out)
        out = cmdp.get("", "CMD", True)
        self.assertTrue(out, "run")
        out = cmdp.get("--bindhome", "CMD_OPT", True)
        self.assertEqual(out, [True])

        argv = ["udocker", "export", "-o", "cont.tar", "12345"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        out = cmdp.get("", "CMD", True)
        cmdp.get("-o")
        tarfile = cmdp.get("P1")
        container_id = cmdp.get("P2")
        self.assertTrue(out, "export")
        self.assertTrue(tarfile, "cont.tar")
        self.assertTrue(container_id, "12345")

    # def test_05_declare_options(self):
    #     """Test05 CmdParser().declare_options()."""

    # def test_06__get_option(self):
    #     """Test06 CmdParser()._get_option()."""

    # def test_07__get_param(self):
    #     """Test07 CmdParser()._get_param()."""


    def test_08_move_options_front(self):
        """Test08 options written after the arguments are moved first"""
        cmdp = CmdParser()
        cmdp.parse(["udocker", "manifest", "annotate", "list:v1", "img:v1",
                    "--arch=arm", "--os", "linux", "--amend"])
        moved = cmdp.move_options_front({
            "--arch": True, "--os": True, "--amend": False})
        self.assertEqual(moved[:3], ["--arch=arm", "--os", "linux"])
        self.assertIn("--amend", moved)
        self.assertEqual(cmdp.get("--arch="), "arm")
        self.assertEqual(cmdp.get("--os="), "linux")
        self.assertTrue(cmdp.get("--amend"))
        self.assertEqual(cmdp.get("P+"), ["list:v1", "img:v1"])
        self.assertFalse(cmdp.missing_options())

    def test_09_interspersed_options(self):
        """Test09 docker options are read after positional arguments"""
        cmdp = CmdParser()
        cmdp.parse(["udocker", "stop", "mycont", "-t", "5"])
        self.assertEqual(cmdp.get("-t="), "5")
        self.assertEqual(cmdp.get("P1"), "mycont")

        cmdp = CmdParser()
        cmdp.parse(["udocker", "logs", "mycont", "-f", "--tail", "10"])
        self.assertTrue(cmdp.get("-f"))
        self.assertEqual(cmdp.get("--tail="), "10")

        cmdp = CmdParser()
        cmdp.parse(["udocker", "build", ".", "-t", "img:tag"])
        self.assertEqual(cmdp.get("-t="), "img:tag")
        self.assertEqual(cmdp.get("P1"), ".")

    def test_10_container_commands_stop_at_the_image(self):
        """Test10 run/create/exec keep the flags after the image for it"""
        cmdp = CmdParser()
        cmdp.parse(["udocker", "run", "myimage", "-v", "/x:/y"])
        self.assertFalse(cmdp.get("-v="))
        self.assertEqual(cmdp.get("P1"), "myimage")

        cmdp = CmdParser()
        cmdp.parse(["udocker", "container", "run", "myimage", "--rm"])
        self.assertFalse(cmdp.get("--rm"))

        cmdp = CmdParser()
        cmdp.parse(["udocker", "exec", "mycont", "-i", "cmd"])
        self.assertFalse(cmdp.get("-i"))
        self.assertEqual(cmdp.get("P1"), "mycont")


if __name__ == '__main__':
    main()

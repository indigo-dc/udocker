#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: docker argument count blocks
"""

import contextlib
import io
from unittest import TestCase, main

from udocker import help as help_page
from udocker.cli import docker_usage_error
from udocker.umain import UMain


def _capture(function, *args):
    """Return (status, stderr text) of one call"""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        status = function(*args)
    return (status, err.getvalue())


def _arity(*argv):
    """Run the argument count check on a command line"""
    return _capture(UMain(["udocker"] + list(argv))._check_arity)


class UsageErrorTestCase(TestCase):
    """The five docker wordings of the argument count block"""

    def _block(self, command, minimum, maximum=None):
        (status, text) = _capture(docker_usage_error, command, minimum,
                                  maximum)
        return (status, text)

    def test_01_exact(self):
        """Test01 exact count: requires N arguments"""
        (dummy, text) = self._block("tag", 2, 2)
        self.assertIn("udocker: 'udocker tag' requires 2 arguments", text)
        self.assertIn("Usage:  udocker tag SOURCE_IMAGE[:TAG] "
                      "TARGET_IMAGE[:TAG]", text)
        self.assertIn("Run 'udocker tag --help' for more information", text)

    def test_02_at_least(self):
        """Test02 minimum only: requires at least N arguments"""
        (dummy, text) = self._block("exec", 2, None)
        self.assertIn("requires at least 2 arguments", text)
        self.assertIn("See 'udocker exec --help' for more information", text)

    def test_03_at_most(self):
        """Test03 maximum only: requires at most N argument"""
        (dummy, text) = self._block("login", 0, 1)
        self.assertIn("requires at most 1 argument", text)
        self.assertIn("Run 'udocker login --help' for more information", text)

    def test_04_range(self):
        """Test04 both bounds: at least N and at most M arguments"""
        (dummy, text) = self._block("commit", 1, 2)
        self.assertIn("requires at least 1 and at most 2 arguments", text)

    def test_05_accepts_none(self):
        """Test05 no arguments at all"""
        (dummy, text) = self._block("ps", 0, 0)
        self.assertIn("udocker: 'udocker ps' accepts no arguments", text)


class ArityCheckTestCase(TestCase):
    """The check runs before the repository and the tools install"""

    def test_01_missing(self):
        """Test01 missing arguments produce the docker block"""
        for (argv, expected) in (
                (["tag"], "'udocker tag' requires 2 arguments"),
                (["cp", "a"], "'udocker cp' requires 2 arguments"),
                (["ps", "extra"], "'udocker ps' accepts no arguments"),
                (["version", "extra"], "'udocker version' accepts no "
                                       "arguments"),
                (["logs", "a", "b"], "'udocker logs' requires 1 argument"),
                (["pull"], "'udocker pull' requires 1 argument"),
                (["exec", "c"], "'udocker exec' requires at least 2 "
                                "arguments"),
                (["images", "a", "b"], "'udocker images' requires at most 1 "
                                       "argument"),
                (["login", "a", "b"], "'udocker login' requires at most 1 "
                                      "argument"),
                (["commit", "a", "b", "c"], "'udocker commit' requires at "
                                            "least 1 and at most 2 arguments"),
                (["run"], "'udocker run' requires at least 1 argument"),
                (["pull", "--platform", "linux/amd64"],
                 "'udocker pull' requires 1 argument")):
            (status, text) = _arity(*argv)
            self.assertEqual(status, 1, argv)
            self.assertIn(expected, text, argv)

    def test_02_valid(self):
        """Test02 valid command lines pass the check"""
        for argv in (["tag", "a", "b"], ["ps", "-a"], ["ps", "--last", "5"],
                     ["images", "ubuntu"], ["login"], ["logout", "server"],
                     ["logs", "--tail", "5", "c"], ["load", "-i", "image.tar"],
                     ["load"], ["exec", "-i", "c", "sh"],
                     ["run", "--name=x", "busybox"], ["run", "-v", "/data",
                                                      "busybox"],
                     ["build", "-t", "x", "."], ["commit", "a"],
                     ["stats"], ["inspect", "--format", "{{.Name}}", "c"]):
            (status, text) = _arity(*argv)
            self.assertIsNone(status, argv)
            self.assertEqual(text, "", argv)

    def test_03_help_and_unknown_flag(self):
        """Test03 help and unknown flags are left to the later handlers"""
        for argv in (["tag", "--help"], ["ps", "-h"],
                     ["tag", "--nope", "a", "b"], ["run", "--nope"]):
            (status, text) = _arity(*argv)
            self.assertIsNone(status, argv)
            self.assertEqual(text, "", argv)

    def test_04_option_kinds(self):
        """Test04 the docstring flag classifier knows value flags"""
        (values, booleans) = help_page.option_kinds(
            "ps: list containers\n"
            "-a, --all              :all\n"
            "-f, --filter=<key>     :filter\n"
            "-i <image-file>        :input file\n"
            "--format=json          :json\n"
            "-q, --quiet            :quiet\n")
        self.assertEqual(values, {"-f", "--filter", "-i", "--format"})
        self.assertEqual(booleans, {"-a", "--all", "-q", "--quiet"})


if __name__ == '__main__':
    main()

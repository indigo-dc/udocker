#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: docker-style help pages
"""

import os
from unittest import TestCase, main

from udocker import help as help_page


DOCSTRING = """\
ps: list containers
-a, --all                  :show all containers (default: running)
-f, --filter=<key=value>   :filter by status, name or id
--format=json              :print the container list as JSON
--volume=/data:/mnt        :mount host directory /data in /mnt
--volume=<name>:/mnt       :mount named volume <name> in /mnt
--ulimit=<name=soft[:hard]>:set a resource limit
-v, --volumes              :remove the volumes, they are kept; clean them with
                           volume prune
"""


class TopPageTestCase(TestCase):
    """Top level page layout"""

    def setUp(self):
        self.text = help_page.top("udocker")
        self.lines = self.text.splitlines()

    def test_01_header(self):
        """Test01 Usage, description and the docker sections"""
        self.assertEqual(self.lines[0], "Usage:  udocker [OPTIONS] COMMAND")
        self.assertIn("A self-sufficient runtime for containers",
                      self.lines[2])
        for title in ("Common Commands:", "Management Commands:",
                      "Commands:", "udocker Commands:", "Global Options:"):
            self.assertIn(title, self.lines)

    def test_02_commands_padded(self):
        """Test02 command names are padded the way docker pads them"""
        line = [one for one in self.lines if one.startswith("  run ")][0]
        self.assertEqual(line[:14], "  run         ")
        self.assertTrue(line[14:].strip())

    def test_03_footer(self):
        """Test03 trailing docker hint"""
        self.assertIn("Run 'udocker COMMAND --help' for more information on "
                      "a command.", self.text)
        self.assertIn("https://github.com/sulinivan/udocker", self.text)

    def test_04_no_daemon_commands(self):
        """Test04 daemon only commands are not advertised"""
        self.assertNotIn("  swarm ", self.text)
        self.assertNotIn("  service ", self.text)
        self.assertNotIn("  plugin ", self.text)


class CommandPageTestCase(TestCase):
    """Command page layout and the docstring parser"""

    def setUp(self):
        self.text = help_page.command("udocker", "ps", DOCSTRING,
                                      ("container ls", "container ps"))
        self.lines = self.text.splitlines()

    def test_01_usage_and_description(self):
        """Test01 Usage line comes from the table, description from the data"""
        self.assertEqual(self.lines[0], "Usage:  udocker ps [OPTIONS]")
        self.assertEqual(self.lines[2], "List containers")

    def test_02_aliases(self):
        """Test02 aliases include the canonical command last"""
        index = self.lines.index("Aliases:")
        self.assertEqual(
            self.lines[index + 1],
            "  udocker container ls, udocker container ps, udocker ps")

    def test_03_options_block(self):
        """Test03 options are aligned, sorted and free of the colon style"""
        index = self.lines.index("Options:")
        options = self.lines[index + 1:]
        self.assertTrue(options[0].startswith("  -a, --all"))
        self.assertNotIn(" :", self.text)
        names = [one.split()[0] for one in options if one.startswith("      --")]
        self.assertEqual(names, sorted(names))
        self.assertIn("Show all containers (default: running)", options[0])

    def test_04_value_with_colon(self):
        """Test04 a colon inside the value is not the description separator"""
        line = [one for one in self.lines
                if one.startswith("      --volume=/data:/mnt")][0]
        self.assertIn("Mount host directory /data in /mnt", line)

    def test_05_duplicate_and_continuation(self):
        """Test05 one row per flag, wrapped lines joined"""
        volume = [one for one in self.lines if "--volume=" in one]
        self.assertEqual(len(volume), 1)
        flat = " ".join(self.text.split())
        self.assertIn("Mount named volume <name> in /mnt", flat)
        self.assertIn("clean them with volume prune", flat)
        self.assertEqual(len([one for one in self.lines
                              if one.startswith("  -v, ")]), 1)

    def test_06_colon_without_spaces(self):
        """Test06 '--flag=value:description' still parses as an option"""
        line = [one for one in self.lines if "--ulimit=" in one][0]
        self.assertIn("Set a resource limit", line)

    def test_07_long_description_wraps(self):
        """Test07 long text wraps under the description column"""
        doc = ("build: build an image\n"
               "--cache-from=<image>   :" + "cache source " * 20 + "\n")
        text = help_page.command("udocker", "build", doc)
        lines = text.splitlines()
        index = lines.index("Options:")
        column = lines[index + 1].index("Cache source")
        self.assertGreater(column, 20)
        for line in lines[index + 2:]:
            if line.strip():
                self.assertEqual(line[:column].strip(), "")


class GroupPageTestCase(TestCase):
    """Group page layout"""

    def test_01_volume_group(self):
        """Test01 Usage, commands and trailing hint"""
        lines = help_page.group("udocker", "volume").splitlines()
        self.assertEqual(lines[0], "Usage:  udocker volume COMMAND")
        self.assertEqual(lines[2], "Manage named volumes")
        self.assertIn("Commands:", lines)
        self.assertIn("  create      Create a volume", lines)
        self.assertIn("Run 'udocker volume COMMAND --help' for more "
                      "information on a command.", lines)


class NoOptionsTestCase(TestCase):
    """A command without options keeps the page without an Options block"""

    def test_01_no_options(self):
        """Test01 Options section is omitted"""
        text = help_page.command("udocker", "wait", "wait: wait for exit\n")
        self.assertNotIn("Options:", text)
        self.assertEqual(text.splitlines()[0],
                         "Usage:  udocker wait CONTAINER [CONTAINER...]")


if __name__ == '__main__':
    main()

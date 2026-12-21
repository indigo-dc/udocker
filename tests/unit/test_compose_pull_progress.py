#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: compose pull layer progress events

The child `udocker pull` prints docker style layer lines
("<12-hex>: Pulling fs layer", ...); compose turns each of them into an
event whose parent is the "Image <ref>" row, like docker compose v5.
No network and no child process is used here.
"""

import contextlib
import io
import json
import unittest
from unittest.mock import patch

from udocker import compose

LAYER_ID = "59bf1c3509f5"
PULL_LINES = [
    "Info: loading manifest",
    "%s: Pulling fs layer" % LAYER_ID,
    "%s: Downloading" % LAYER_ID,
    "%s: Verifying Checksum" % LAYER_ID,
    "%s: Download complete" % LAYER_ID,
    "%s: Extracting" % LAYER_ID,
    "%s: Pull complete" % LAYER_ID,
]
LAYER_STATUS = {"Pulling fs layer": "Working", "Downloading": "Working",
                "Verifying Checksum": "Working", "Download complete": "Done",
                "Extracting": "Working", "Pull complete": "Done"}


class FakeProject(object):
    """The minimal compose project surface used by _pull_services"""

    def plan(self, service):
        """The plan of one service"""
        return {"image": "alpine", "build": None}


class FakePull(object):
    """Stand-in for compose._udocker feeding canned pull output"""

    def __init__(self, status=0, lines=(), list_output=False):
        self.status = status
        self.lines = list(lines)
        self.list_output = list_output
        self.calls = []

    def __call__(self, args, stream=False, consumer=None):
        """Emulate the child: stream lines to the consumer, return output"""
        self.calls.append({"args": list(args), "stream": stream,
                           "consumer": consumer})
        if stream and consumer is not None:
            for line in self.lines:
                consumer(line)
        if self.list_output:
            return (self.status, list(self.lines))
        return (self.status, "".join(line + "\n" for line in self.lines))


class ComposePullProgressTestCase(unittest.TestCase):
    """The plain, json, tty and quiet views of the pull layer events"""

    def run_pull(self, mode, options=None, fake=None):
        """Run _pull_services with a fake child and captured progress"""
        fake = fake or FakePull(lines=PULL_LINES)
        out = io.StringIO()
        progress = compose.Progress(mode, True, out=out)
        progress.start("pull")
        pull_options = {"--policy": "always"}
        pull_options.update(options or {})
        with patch.object(compose, "_udocker", fake), \
                contextlib.redirect_stderr(io.StringIO()):
            ok = compose._pull_services(FakeProject(), ["web"], pull_options,
                                        progress)
        progress.done(ok)
        return (ok, out.getvalue(), fake)

    def test_plain_prints_one_line_per_layer(self):
        """Plain prints the layer lines flat, parent rows kept as is"""
        (ok, text, fake) = self.run_pull("plain")
        self.assertTrue(ok)
        self.assertEqual(text.splitlines(), [
            " Image alpine Pulling ",
            " 59bf1c3509f5 Pulling fs layer ",
            " 59bf1c3509f5 Downloading ",
            " 59bf1c3509f5 Verifying Checksum ",
            " 59bf1c3509f5 Download complete ",
            " 59bf1c3509f5 Extracting ",
            " 59bf1c3509f5 Pull complete ",
            " Image alpine Pulled ",
        ])
        self.assertEqual(fake.calls[0]["args"], ["pull", "alpine"])
        self.assertTrue(fake.calls[0]["stream"])
        self.assertIsNotNone(fake.calls[0]["consumer"])

    def test_json_carries_parent_id(self):
        """Json marks every layer event with parent_id of the image row"""
        (ok, text, fake) = self.run_pull("json")
        self.assertTrue(ok)
        records = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(records[0], {"id": "Image alpine",
                                      "status": "Working", "text": "Pulling"})
        self.assertEqual(records[-1], {"id": "Image alpine",
                                       "status": "Done", "text": "Pulled"})
        layers = [record for record in records if record["id"] == LAYER_ID]
        self.assertEqual(len(layers), len(PULL_LINES) - 1)
        self.assertEqual(layers[-1],
                         {"id": LAYER_ID, "parent_id": "Image alpine",
                          "status": "Done", "text": "Pull complete"})
        for record in layers:
            self.assertEqual(record["parent_id"], "Image alpine")
            self.assertEqual(record["status"], LAYER_STATUS[record["text"]])

    def test_tty_keeps_only_the_image_row(self):
        """Tty aggregates the layers into the image row, no layer row"""
        (ok, text, fake) = self.run_pull("tty")
        self.assertTrue(ok)
        self.assertNotIn(LAYER_ID, text)
        self.assertIn("Image alpine", text)
        self.assertIn("Pulled", text)

    def test_failure_error_row_keeps_last_line(self):
        """A failed pull reports the last child line in the image row"""
        fake = FakePull(1, ["boom"], list_output=True)
        (ok, text, fake) = self.run_pull("plain", fake=fake)
        self.assertFalse(ok)
        self.assertEqual(text.splitlines(), [
            " Image alpine Pulling ",
            " Image alpine Error boom",
        ])

    def test_quiet_pull_skips_the_consumer(self):
        """--quiet-pull pulls without any progress information"""
        (ok, text, fake) = self.run_pull("plain", {"--quiet-pull": True})
        self.assertTrue(ok)
        self.assertEqual(text.splitlines(), [" Image alpine Pulling ",
                                             " Image alpine Pulled "])
        self.assertNotIn(LAYER_ID, text)
        self.assertFalse(fake.calls[0]["stream"])
        self.assertIsNone(fake.calls[0]["consumer"])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python

# -*- coding: utf-8 -*-
"""
udocker unit tests: docker style pull transcript

The pull code prints a per-layer transcript like docker
("e1f0a4c2c3d4: Pulling fs layer", ...) instead of the old
"Info: downloading layer" lines. No network is used here: the manifest
and the layer fetches are replaced by local fakes.
"""

import io
import os
import shutil
import tempfile
from contextlib import redirect_stdout
from unittest import TestCase, main

from udocker.cli import UdockerCLI
from udocker.cmdparser import CmdParser
from udocker.config import Config
from udocker.msg import Msg

DIGEST = "sha256:" + "4" * 64
BASE = "sha256:" + "a" * 64
TOP = "sha256:" + "b" * 64
SHORT = {"sha256:" + "a" * 64: "a" * 12,
         "sha256:" + "b" * 64: "b" * 12}

LAYER_STATES = ("Pulling fs layer", "Downloading", "Verifying Checksum",
                "Download complete", "Extracting", "Pull complete")


class FakeLocalRepo(object):
    """Local layer store on a temp dir, no repository metadata is kept"""

    def __init__(self, topdir):
        self.topdir = topdir
        self.layersdir = os.path.join(topdir, "layers")

    def cd_imagerepo(self, imagerepo, tag):
        """Image tag is not present locally"""
        return None

    def setup_imagerepo(self, imagerepo):
        """Image repository directory"""
        return os.path.join(self.topdir, imagerepo)

    def del_imagerepo(self, imagerepo, tag, force):
        """Remove a repository that failed to pull"""
        return None

    def setup_tag(self, tag):
        """Tag directory"""
        return os.path.join(self.topdir, tag)

    def set_version(self, version):
        """Repository version"""
        return version

    def save_json(self, name, data):
        """Save manifest metadata"""
        return True

    def add_image_layer(self, filename, linkname=None):
        """Link a layer into the tag directory"""
        return True


class PullProgressTestCase(TestCase):
    """The docker style pull transcript"""

    def setUp(self):
        Config().getconf()
        Msg().setlevel(Msg.INF)
        self.tmpdir = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmpdir, "layers"))
        self.local = FakeLocalRepo(self.tmpdir)
        self.cli = UdockerCLI(self.local)
        self.api = self.cli.dockerioapi
        self.api.is_v2 = lambda: True
        self.api.get_v2_image_manifest = self._manifest
        self.api.get_v2_image_layer = self._fetch_layer
        self.manifest_digest = True

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _manifest(self, imagerepo, tag, platform=""):
        """Fake v2 manifest, the config blob is not part of fsLayers"""
        hdr = {"X-ND-HTTPSTATUS": "HTTP/1.1 200 OK",
               "content-type":
               "application/vnd.docker.distribution.manifest.v2+json"}
        if self.manifest_digest:
            hdr["Docker-Content-Digest"] = DIGEST
        return (hdr, {"fsLayers": [{"blobSum": TOP}, {"blobSum": BASE}]})

    def _fetch_layer(self, imagerepo, layer_id):
        """Fake layer download that leaves the layer file in the store"""
        with open(os.path.join(self.local.layersdir, layer_id), "w") as filep:
            filep.write("layer-data")
        return True

    def _pull(self, argv):
        """Run do_pull and return (status, output lines)"""
        cmdp = CmdParser()
        cmdp.parse(argv)
        buf = io.StringIO()
        with redirect_stdout(buf):
            status = self.cli.do_pull(cmdp)
        return (status, buf.getvalue().splitlines())

    @staticmethod
    def _layer_lines(*layer_ids):
        """Transcript lines docker prints while fetching these layers"""
        lines = []
        for layer_id in layer_ids:
            short = SHORT[layer_id]
            lines.extend("%s: %s" % (short, state) for state in LAYER_STATES)
        return lines

    def test_01_pull_default_tag(self):
        """Test01 fresh pull without a tag prints the default tag line"""
        (status, lines) = self._pull(["udocker", "pull", "alpine"])
        self.assertEqual(status, 0)
        expected = ["Using default tag: latest",
                    "latest: Pulling from library/alpine"]
        expected += self._layer_lines(BASE, TOP)
        expected += ["Digest: " + DIGEST,
                     "Status: Downloaded newer image for alpine:latest"]
        self.assertEqual(lines, expected)
        self.assertNotIn("Info: downloading layer", "\n".join(lines))

    def test_02_pull_explicit_tag(self):
        """Test02 an explicit tag prints no default tag line"""
        (status, lines) = self._pull(["udocker", "pull", "alpine:3.19"])
        self.assertEqual(status, 0)
        expected = ["3.19: Pulling from library/alpine"]
        expected += self._layer_lines(BASE, TOP)
        expected += ["Digest: " + DIGEST,
                     "Status: Downloaded newer image for alpine:3.19"]
        self.assertEqual(lines, expected)

    def test_03_pull_up_to_date(self):
        """Test03 a second pull of the same tag reports it is up to date"""
        self._pull(["udocker", "pull", "alpine:latest"])
        (status, lines) = self._pull(["udocker", "pull", "alpine:latest"])
        self.assertEqual(status, 0)
        self.assertEqual(lines, [
            "latest: Pulling from library/alpine",
            "Digest: " + DIGEST,
            "Status: Image is up to date for alpine:latest",
        ])

    def test_04_pull_prefetched_layer(self):
        """Test04 a layer already in the store gets no transcript lines"""
        with open(os.path.join(self.local.layersdir, BASE), "w") as filep:
            filep.write("layer-data")
        (status, lines) = self._pull(["udocker", "pull", "alpine:latest"])
        self.assertEqual(status, 0)
        expected = ["latest: Pulling from library/alpine"]
        expected += self._layer_lines(TOP)
        expected += ["Digest: " + DIGEST,
                     "Status: Downloaded newer image for alpine:latest"]
        self.assertEqual(lines, expected)
        self.assertFalse(any(line.startswith(SHORT[BASE] + ":")
                             for line in lines))

    def test_05_short_layer_ids(self):
        """Test05 layer ids are the first 12 hex characters only"""
        (dummy, lines) = self._pull(["udocker", "pull", "alpine:latest"])
        layer_lines = [line for line in lines if line.startswith("a" * 12)]
        self.assertEqual(len(layer_lines), 6)
        for line in layer_lines:
            (layer_id, dummy_state) = line.split(": ", 1)
            self.assertEqual(layer_id, "a" * 12)
        self.assertFalse(any("sha256:" in line for line in layer_lines))

    def test_06_quiet(self):
        """Test06 --quiet prints the image digest only, no transcript"""
        (status, lines) = self._pull(["udocker", "pull", "--quiet", "alpine"])
        self.assertEqual(status, 0)
        self.assertEqual(lines, [DIGEST])

    def test_07_no_manifest_digest(self):
        """Test07 no Digest line when the manifest digest is unknown"""
        self.manifest_digest = False
        (status, lines) = self._pull(["udocker", "pull", "alpine:latest"])
        self.assertEqual(status, 0)
        self.assertFalse(any(line.startswith("Digest:") for line in lines))
        self.assertEqual(lines[-1],
                         "Status: Downloaded newer image for alpine:latest")

    def test_08_v1_fallback_transcript(self):
        """Test08 the v1 download loop prints the same transcript helper"""
        layer_ids = ["e1f0a4c2c3d4" + "0" * 52,
                     "5f2b9c8d7e6f" + "1" * 52]
        self.api.get_v1_image_json = lambda endpoint, layer_id: True
        self.api.get_v1_image_layer = lambda endpoint, layer_id: True
        buf = io.StringIO()
        with redirect_stdout(buf):
            files = self.api.get_v1_layers_all("docker.io", layer_ids)
        lines = buf.getvalue().splitlines()
        expected = []
        for layer_id in reversed(layer_ids):
            expected.extend("%s: %s" % (layer_id[:12], state)
                            for state in LAYER_STATES)
        self.assertEqual(lines, expected)
        self.assertEqual(files, [layer_ids[1] + ".json",
                                 layer_ids[1] + ".layer",
                                 layer_ids[0] + ".json",
                                 layer_ids[0] + ".layer"])


if __name__ == '__main__':
    main()

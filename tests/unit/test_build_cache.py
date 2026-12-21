#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: build layer cache behind --cache-from / --no-cache
"""

import contextlib
import io
import json
import os
import shutil
import tempfile
from unittest import TestCase, main
from unittest.mock import patch

from udocker import compat
from udocker.cmdparser import CmdParser
from udocker.cli import UdockerCLI
from udocker.config import Config
from udocker.container.dockerfile import ContainerBuilder
from udocker.container.localrepo import LocalRepository
from udocker.umain import UMain


class BuildCacheTestCase(TestCase):
    """ContainerBuilder reuses cached layers keyed by the instruction chain."""

    BASE_ID = "b" * 64

    def setUp(self):
        for key in ("reposdir", "layersdir", "containersdir", "bindir",
                    "libdir", "docdir"):
            Config.conf[key] = None
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        Config.conf["keystore"] = self.tmpdir + "/keystore"
        self.localrepo = LocalRepository(self.tmpdir + "/repo")
        self.assertTrue(self.localrepo.create_repo())
        self.context = self.tmpdir + "/context"
        os.makedirs(self.context)

    def _write(self, path, data):
        with open(path, "w") as filep:
            filep.write(data)

    def _read(self, path):
        with open(path, "r") as filep:
            return filep.read()

    @staticmethod
    @contextlib.contextmanager
    def _capture():
        output = io.StringIO()
        with contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(output):
            yield output

    def _dockerfile(self, content):
        self._write(self.context + "/Dockerfile", content)
        return self.context

    def _container(self, container_id, base_files=None,
                   base_id=None):
        """A build container created from the same base image id"""
        container_dir = self.localrepo.setup_container(
            "base", "latest", container_id)
        self.assertTrue(container_dir)
        self.localrepo.save_json(container_dir + "/container.json", {
            "id": self.BASE_ID if base_id is None else base_id,
            "config": {},
        })
        for (name, data) in (base_files or {}).items():
            path = container_dir + "/ROOT/" + name
            if not os.path.isdir(os.path.dirname(path)):
                os.makedirs(os.path.dirname(path))
            self._write(path, data)
        return container_dir

    def _builder(self, container_id, **kwargs):
        return ContainerBuilder(self.localrepo, container_id, self.context,
                                **kwargs)

    def _cache_index(self):
        path = self.localrepo.topdir + "/buildcache.json"
        with open(path, "r") as filep:
            return json.load(filep)

    def _ancestry(self):
        return self.localrepo.load_json("ancestry")

    def _base_image(self):
        """A local FROM image so that build never goes to the network"""
        container_dir = self.localrepo.setup_container(
            "cachebase", "latest", "baseimage")
        self.assertTrue(container_dir)
        self._write(container_dir + "/ROOT/base.txt", "base")
        builder = ContainerBuilder(self.localrepo, "baseimage")
        self.assertTrue(builder.commit("cachebase", "latest"))

    def test_01_second_build_reuses_every_layer(self):
        """Test01 the first build indexes one entry per filesystem step,
        the second build of the same Dockerfile reuses every layer and the
        image ancestry is exactly the same."""
        self._write(self.context + "/a.txt", "a")
        self._write(self.context + "/b.txt", "b")
        steps = [("COPY", "a.txt /a.txt"), ("COPY", "b.txt /b.txt")]
        base_files = {"etc/base.conf": "base"}

        self._container("build1", base_files=base_files)
        builder1 = self._builder("build1")
        with self._capture() as out1:
            self.assertTrue(builder1.run_instructions(steps))
        self.assertEqual(len(builder1.stage_layers), 3)
        for layer_id in builder1.stage_layers:
            self.assertIn(" ---> " + layer_id[:12], out1.getvalue())

        self.assertTrue(builder1.commit("cache/image", "one"))
        ancestry1 = self._ancestry()
        self.assertEqual(ancestry1, list(reversed(builder1.stage_layers)))

        index = self._cache_index()
        self.assertEqual(len(index), 3)
        self.assertEqual({entry["layer"] for entry in index.values()},
                         set(builder1.stage_layers))

        self._container("build2", base_files=base_files)
        builder2 = self._builder("build2")
        with self._capture() as out2:
            self.assertTrue(builder2.run_instructions(steps))
        self.assertEqual(out2.getvalue().count(" ---> Using cache"), 3)
        self.assertEqual(builder2.stage_layers, builder1.stage_layers)

        self.assertTrue(builder2.commit("cache/image", "two"))
        self.assertEqual(self._ancestry(), ancestry1)

    def test_02_copy_source_invalidates_from_that_layer_on(self):
        """Test02 editing a COPY source rewrites that layer and every later
        one, while the untouched earlier metadata layer is reused."""
        self._write(self.context + "/a.txt", "a")
        self._write(self.context + "/b.txt", "b-one")
        self._write(self.context + "/c.txt", "c")
        steps = [("ENV", "MODE=keep"),
                 ("COPY", "a.txt /a.txt"),
                 ("COPY", "b.txt /b.txt"),
                 ("COPY", "c.txt /c.txt")]

        self._container("build1")
        builder1 = self._builder("build1")
        with self._capture() as out1:
            self.assertTrue(builder1.run_instructions(steps))
        self.assertEqual(len(builder1.stage_layers), 4)

        self._write(self.context + "/b.txt", "b-two")
        self._container("build2")
        builder2 = self._builder("build2")
        with self._capture() as out2:
            self.assertTrue(builder2.run_instructions(steps))
        text = out2.getvalue()

        # the ENV layer is untouched and comes from the cache
        self.assertEqual(builder2.stage_layers[0],
                         builder1.stage_layers[0])
        self.assertEqual(text.count(" ---> Using cache"), 1)
        # the edited COPY and the COPY after it are new layers, and the
        # second build did not print their ids as cache hits
        self.assertNotEqual(builder2.stage_layers[2],
                            builder1.stage_layers[2])
        self.assertNotEqual(builder2.stage_layers[3],
                            builder1.stage_layers[3])

    def test_03_no_cache_reuses_nothing_but_stores(self):
        """Test03 --no-cache bypasses the index for lookups but still
        stores the layers, so a following normal build hits them."""
        self._write(self.context + "/a.txt", "a")
        steps = [("COPY", "a.txt /a.txt")]

        self._container("build1")
        builder1 = self._builder("build1")
        with self._capture() as out1:
            self.assertTrue(builder1.run_instructions(steps))
        self.assertEqual(len(builder1.stage_layers), 1)

        self._container("build2")
        builder2 = self._builder("build2", no_cache=True)
        with self._capture() as out2:
            self.assertTrue(builder2.run_instructions(steps))
        self.assertNotIn(" ---> Using cache", out2.getvalue())
        self.assertNotEqual(builder2.stage_layers, builder1.stage_layers)

        self._container("build3")
        builder3 = self._builder("build3")
        with self._capture() as out3:
            self.assertTrue(builder3.run_instructions(steps))
        self.assertIn(" ---> Using cache", out3.getvalue())
        self.assertEqual(builder3.stage_layers, builder2.stage_layers)

    def test_04_cache_from_reuses_earlier_image_layers(self):
        """Test04 --cache-from reads the build_cache of a local image into
        the index when the index itself was deleted."""
        self._base_image()
        self._write(self.context + "/a.txt", "a")
        self._write(self.context + "/b.txt", "b")
        self._dockerfile("FROM cachebase:latest\n"
                         "COPY a.txt /a.txt\n"
                         "ENV BUILT=1\n"
                         "COPY b.txt /b.txt\n")

        cmdp = CmdParser()
        cmdp.parse(["udocker", "build", "-t", "out:1", self.context])
        cli = UdockerCLI(self.localrepo)
        with self._capture() as out1:
            self.assertEqual(cli.do_build(cmdp), 0)
        self.assertNotIn(" ---> Using cache", out1.getvalue())

        self.assertTrue(self.localrepo.cd_imagerepo("out", "1"))
        ancestry1 = self._ancestry()
        (image_json, dummy) = self.localrepo.get_image_attributes()
        self.assertTrue(image_json["build_cache"])

        os.remove(self.localrepo.topdir + "/buildcache.json")
        # space separated form through the compat shim, as docker scripts
        # usually write it
        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "build", "-t", "out:2",
             "--cache-from", "out:1", self.context])
        self.assertIsNone(refusal)
        cmdp = CmdParser()
        cmdp.parse(argv)
        cli = UdockerCLI(self.localrepo)
        with self._capture() as out2:
            self.assertEqual(cli.do_build(cmdp), 0)
        self.assertIn(" ---> Using cache", out2.getvalue())

        self.assertTrue(self.localrepo.cd_imagerepo("out", "2"))
        self.assertEqual(self._ancestry(), ancestry1)

    def test_05_cache_from_missing_image(self):
        """Test05 an unknown --cache-from image aborts the build"""
        self._dockerfile("FROM cachebase:latest\n")
        cmdp = CmdParser()
        cmdp.parse(["udocker", "build", "--cache-from", "nosuch:tag",
                    self.context])
        cli = UdockerCLI(self.localrepo)
        with self._capture() as output:
            self.assertEqual(cli.do_build(cmdp), 1)
        self.assertIn("Error: cache-from image not found: nosuch:tag",
                      output.getvalue())

    def test_06_metadata_change_invalidates_following_layers(self):
        """Test06 a changed ENV value invalidates the layers after it"""
        self._write(self.context + "/a.txt", "a")

        self._container("build1")
        builder1 = self._builder("build1")
        with self._capture() as out1:
            self.assertTrue(builder1.run_instructions(
                [("ENV", "MODE=one"), ("COPY", "a.txt /a.txt")]))
        self.assertEqual(len(builder1.stage_layers), 2)

        self._container("build2")
        builder2 = self._builder("build2")
        with self._capture() as out2:
            self.assertTrue(builder2.run_instructions(
                [("ENV", "MODE=two"), ("COPY", "a.txt /a.txt")]))
        text = out2.getvalue()
        self.assertNotEqual(builder2.stage_layers[0],
                            builder1.stage_layers[0])
        self.assertNotEqual(builder2.stage_layers[1],
                            builder1.stage_layers[1])
        self.assertNotIn(" ---> Using cache", text)

    @staticmethod
    def _fake_fetch(data):
        """Stand-in for a remote ADD download, no network in the tests"""
        def fetch(url, dest_path, dest_is_dir, chown, chmod, checksum=None):
            target = os.path.join(dest_path,
                                  os.path.basename(url)) if dest_is_dir \
                else dest_path
            if not os.path.isdir(os.path.dirname(target)):
                os.makedirs(os.path.dirname(target))
            with open(target, "w") as filep:
                filep.write(data)
            return True
        return fetch

    def test_08_iidfile_contains_the_image_id(self):
        """Test08 --iidfile reaches do_build and gets sha256:<image id> of
        the committed image, with no trailing newline."""
        # the shim keeps the flag and its space separated value
        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "build", "--iidfile", "/tmp/not-used", "."])
        self.assertIsNone(refusal)
        parser = CmdParser()
        parser.parse(argv)
        self.assertEqual(parser.get("--iidfile="), "/tmp/not-used")

        self._base_image()
        self._write(self.context + "/a.txt", "a")
        self._dockerfile("FROM cachebase:latest\nCOPY a.txt /a.txt\n")
        iidfile = self.tmpdir + "/iid.txt"
        cmdp = CmdParser()
        cmdp.parse(["udocker", "build", "-t", "iid:1",
                    "--iidfile", iidfile, self.context])
        cli = UdockerCLI(self.localrepo)
        with self._capture():
            self.assertEqual(cli.do_build(cmdp), 0)

        self.assertTrue(self.localrepo.cd_imagerepo("iid", "1"))
        (image_json, dummy) = self.localrepo.get_image_attributes()
        self.assertEqual(self._read(iidfile),
                         "sha256:" + image_json["id"])
        self.assertFalse(self._read(iidfile).endswith("\n"))

    def test_09_remote_add_is_never_cached(self):
        """Test09 ADD from an HTTP URL depends on remote content, so it and
        the layers after it are executed on every build instead of being
        served from the cache."""
        url = "https://example.invalid/blob.txt"
        self._write(self.context + "/local.txt", "local")
        steps = [("ADD", url + " /blob.txt"),
                 ("COPY", "local.txt /local.txt")]
        self._container("build1")
        builder1 = self._builder("build1")
        with patch.object(ContainerBuilder, "_fetch_url",
                          side_effect=self._fake_fetch("one")):
            self.assertTrue(builder1.run_instructions(steps))
        self.assertEqual(self._read(builder1.container_root + "/blob.txt"),
                         "one")

        self._container("build2")
        builder2 = self._builder("build2")
        with patch.object(ContainerBuilder, "_fetch_url",
                          side_effect=self._fake_fetch("two")):
            with self._capture() as out2:
                self.assertTrue(builder2.run_instructions(steps))
        self.assertNotEqual(builder2.stage_layers,
                            builder1.stage_layers)
        self.assertEqual(self._read(builder2.container_root + "/blob.txt"),
                         "two")
        # the second run executed the ADD again, a cached layer would have
        # printed the reuse line and kept the old remote content
        self.assertEqual(out2.getvalue().count(" ---> Using cache"), 0)

    def test_07_cache_from_reaches_build_and_cache_to_is_unknown(self):
        """Test07 --cache-from is not dropped by the shim, --cache-to still
        produces the docker unknown flag block."""
        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "build", "--cache-from", "out:1", "."])
        self.assertIsNone(refusal)
        self.assertIn("--cache-from", argv)
        self.assertIn("out:1", argv)
        parser = CmdParser()
        parser.parse(argv)
        self.assertEqual(
            parser.get("--cache-from=", "CMD_OPT", True), ["out:1"])

        (argv, refusal, dummy) = compat.rewrite(
            ["udocker", "build", "--cache-to", "x", "."])
        self.assertIsNone(refusal)
        self.assertIn("--cache-to", argv)

        with patch('udocker.umain.Msg'), \
                patch('udocker.umain.UdockerCLI'), \
                patch('udocker.umain.LocalRepository') as mock_local, \
                patch('udocker.umain.os.geteuid', return_value=1000):
            mock_local.return_value.is_repo.return_value = True
            umain = UMain(["udocker", "build", "--cache-to", "x", "."])
            with patch('udocker.cli.Msg') as mock_msg:
                self.assertEqual(umain.execute(), 125)
            text = mock_msg.return_value.err.call_args[0][0]
        self.assertIn("unknown flag: --cache-to", text)
        self.assertIn("Usage:  udocker build [OPTIONS]", text)


if __name__ == '__main__':
    main()

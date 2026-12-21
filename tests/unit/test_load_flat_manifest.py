#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: docker 28+ flat save archive loading

The newer `docker save` writes every blob as a top level file (config as
sha256:<hex>, layers as <hex>.tar.gz) instead of the per layer
directories, and lists the same digest more than once when a layer is
repeated inside an image. The load has to keep the manifest order as the
layer chain and store every digest once.
"""

import io
import json
import os
import shutil
import tarfile
import tempfile
from unittest import TestCase, main

from udocker.config import Config
from udocker.container.localrepo import LocalRepository
from udocker.container.structure import ContainerStructure
from udocker.docker import DockerLocalFileAPI

CONFIG_NAME = "sha256:" + "c1" * 32


def _layer_tar(files):
    """A gzip compressed layer tar with the given name/content entries"""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for (name, content) in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class FlatManifestLoadTestCase(TestCase):
    """Load a docker save archive in the flat blob layout"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        self.repo = LocalRepository(self.base)
        self.assertTrue(self.repo.create_repo())
        self.save = os.path.join(self.base, "save")
        os.makedirs(self.save)

    def _write_save(self):
        """An image whose manifest repeats one layer: a, b, a, c"""
        config = {"architecture": "amd64", "os": "linux",
                  "config": {"Cmd": ["/bin/true"], "WorkingDir": "/"}}
        with open(os.path.join(self.save, CONFIG_NAME), "w") as filep:
            json.dump(config, filep)
        blobs = {
            "a" * 64: _layer_tar({"a.txt": "a"}),
            "b" * 64: _layer_tar({"b.txt": "b"}),
            "c" * 64: _layer_tar({"c.txt": "c"}),
        }
        names = ["a", "b", "a", "c"]
        layers = []
        for name in names:
            digest = name * 64
            path = os.path.join(self.save, digest + ".tar.gz")
            if not os.path.exists(path):
                with open(path, "wb") as filep:
                    filep.write(blobs[digest])
            layers.append(digest + ".tar.gz")
        manifest = [{"Config": CONFIG_NAME,
                     "RepoTags": ["example/app:1.0"],
                     "Layers": layers}]
        with open(os.path.join(self.save, "manifest.json"), "w") as filep:
            json.dump(manifest, filep)

    def test_load_flat_archive(self):
        """The manifest order is the chain and repeated blobs are stored once"""
        self._write_save()
        loaded = DockerLocalFileAPI(self.repo).load(self.save)
        self.assertEqual(loaded, ["example/app:1.0"])
        tag_dir = self.repo.cd_imagerepo("example/app", "1.0")
        self.assertTrue(tag_dir)
        ancestry = self.repo.load_json("ancestry")
        self.assertEqual(ancestry, ["c" * 64, "a" * 64, "b" * 64, "a" * 64])
        layer = os.path.join(self.repo.layersdir, "a" * 64 + ".layer")
        self.assertTrue(os.path.exists(layer))
        self.assertEqual(self.repo.load_json("container.json")["config"]
                         ["Cmd"], ["/bin/true"])

    def test_create_from_flat_archive(self):
        """Extraction applies the layers in manifest order, base first"""
        self._write_save()
        DockerLocalFileAPI(self.repo).load(self.save)
        container_id = ContainerStructure(self.repo).create_fromimage(
            "example/app", "1.0")
        self.assertTrue(container_id)
        root = os.path.join(self.repo.cd_container(container_id), "ROOT")
        for name in ("a.txt", "b.txt", "c.txt"):
            self.assertTrue(os.path.exists(os.path.join(root, name)))


if __name__ == "__main__":
    main()

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: one diff layer per Dockerfile instruction
"""

import os
import hashlib
import shutil
import socket
import stat
import tarfile
import tempfile
from unittest import TestCase, main

from udocker.config import Config
from udocker.container.localrepo import LocalRepository
from udocker.container.dockerfile import ContainerBuilder
from udocker.container.structure import ContainerStructure


class BuildLayersTestCase(TestCase):
    """ContainerBuilder records one layer per instruction, docker style."""

    CID = "buildcontainer"

    def setUp(self):
        for key in ("reposdir", "layersdir", "containersdir", "bindir",
                    "libdir", "docdir"):
            Config.conf[key] = None
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.localrepo = LocalRepository(self.tmpdir + "/repo")
        self.assertTrue(self.localrepo.create_repo())
        self.container_dir = self.localrepo.setup_container(
            "base", "latest", self.CID)
        self.assertTrue(self.container_dir)
        self.context = self.tmpdir + "/context"
        os.makedirs(self.context)

    def _write(self, path, data):
        with open(path, "w") as filep:
            filep.write(data)

    def _read(self, path):
        with open(path, "r") as filep:
            return filep.read()

    def _builder(self, collect_layers=True):
        return ContainerBuilder(self.localrepo, self.CID, self.context,
                                collect_layers=collect_layers)

    def _build(self, instructions, collect_layers=True):
        builder = self._builder(collect_layers)
        self.assertTrue(builder.run_instructions(instructions))
        return builder

    def _commit_and_create(self, builder, imagerepo="myrepo/myimage",
                           tag="latest"):
        self.assertTrue(builder.commit(imagerepo, tag))
        container_id = ContainerStructure(self.localrepo).create_fromimage(
            imagerepo, tag)
        self.assertTrue(container_id)
        return self.localrepo.cd_container(container_id) + "/ROOT"

    def _image_config(self, imagerepo="myrepo/myimage", tag="latest"):
        self.assertTrue(self.localrepo.cd_imagerepo(imagerepo, tag))
        return self.localrepo.get_image_attributes()

    @staticmethod
    def _sha256(path):
        digest = hashlib.sha256()
        with open(path, "rb") as filep:
            for chunk in iter(lambda: filep.read(65536), b""):
                digest.update(chunk)
        return "sha256:" + digest.hexdigest()

    def test_01_one_layer_per_instruction(self):
        """Test01 COPY, COPY and ENV produce three layers in build order,
        the image created from it has both files and the environment."""
        self._write(self.context + "/a.txt", "content-a")
        self._write(self.context + "/b.txt", "content-b")
        builder = self._build([
            ("COPY", "a.txt /a.txt"),
            ("COPY", "b.txt /b.txt"),
            ("ENV", "BUILD=1"),
        ])
        self.assertEqual(len(builder.stage_layers), 3)
        root = self._commit_and_create(builder)
        tagdir = self.localrepo.cd_imagerepo("myrepo/myimage", "latest")
        ancestry = self.localrepo.load_json("ancestry")
        self.assertEqual(ancestry, list(reversed(builder.stage_layers)))
        for layer_id in ancestry:
            self.assertTrue(os.path.islink(tagdir + "/" + layer_id + ".layer"))
        self.assertTrue(os.path.islink(tagdir + "/" + ancestry[0] + ".json"))
        self.assertEqual(self._read(root + "/a.txt"), "content-a")
        self.assertEqual(self._read(root + "/b.txt"), "content-b")
        (container_json, dummy) = self._image_config()
        self.assertIn("BUILD=1", container_json["config"]["Env"])

    def test_02_later_layer_wins(self):
        """Test02 two COPY of the same path keep the last content when
        the layers are applied oldest first."""
        self._write(self.context + "/a.txt", "first")
        builder = self._build([("COPY", "a.txt /a.txt")])
        self._write(self.context + "/a.txt", "second")
        self.assertTrue(builder.run_instructions([("COPY", "a.txt /a.txt")]))
        self.assertEqual(len(builder.stage_layers), 2)
        root = self._commit_and_create(builder)
        self.assertEqual(self._read(root + "/a.txt"), "second")

    def test_03_whiteout_on_removal(self):
        """Test03 a diff layer that deletes a file whiteouts it, the
        image created from it no longer contains it."""
        self._write(self.context + "/keep.txt", "keep")
        self._write(self.context + "/gone.txt", "gone")
        builder = self._build([
            ("COPY", "keep.txt /keep.txt"),
            ("COPY", "gone.txt /gone.txt"),
        ])
        before = builder._snapshot(builder.container_root)
        os.remove(builder.container_root + "/gone.txt")
        after = builder._snapshot(builder.container_root)
        (layer_id, layer_file) = builder._write_layer(before, after)
        self.assertTrue(layer_id)
        with tarfile.open(layer_file) as tarf:
            self.assertIn("./.wh.gone.txt", tarf.getnames())
        builder.stage_layers.append(layer_id)
        builder.stage_layer_files.append(layer_file)
        root = self._commit_and_create(builder)
        self.assertFalse(os.path.exists(root + "/gone.txt"))
        self.assertEqual(self._read(root + "/keep.txt"), "keep")

    def test_04_metadata_only_instruction_is_empty_layer(self):
        """Test04 a metadata-only instruction yields an empty layer that
        is still part of the image ancestry, even as the first step."""
        self._write(self.context + "/a.txt", "a")
        builder = self._build([
            ("ENV", "A=1"),
            ("COPY", "a.txt /a.txt"),
        ])
        self.assertEqual(len(builder.stage_layers), 2)
        with tarfile.open(builder.stage_layer_files[0]) as tarf:
            self.assertEqual(tarf.getnames(), [])
        self.assertTrue(builder.commit("myrepo/myimage", "latest"))
        ancestry = self.localrepo.load_json("ancestry")
        self.assertEqual(ancestry[1], builder.stage_layers[0])

    def test_05_diff_ids_oldest_first(self):
        """Test05 rootfs.diff_ids has one sha256 per layer, in the same
        order the layers are applied (oldest first)."""
        self._write(self.context + "/a.txt", "a")
        self._write(self.context + "/b.txt", "b")
        builder = self._build([
            ("COPY", "a.txt /a.txt"),
            ("COPY", "b.txt /b.txt"),
            ("CMD", '["run"]'),
        ])
        self.assertTrue(builder.commit("myrepo/myimage", "latest"))
        (container_json, layer_files) = self._image_config()
        diff_ids = container_json["rootfs"]["diff_ids"]
        self.assertEqual(len(diff_ids), 3)
        for diff_id in diff_ids:
            self.assertRegex(diff_id, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(diff_ids,
                         [self._sha256(path) for path in layer_files])
        ancestry = self.localrepo.load_json("ancestry")
        self.assertEqual([os.path.basename(path)[:-len(".layer")]
                          for path in layer_files],
                         list(reversed(ancestry)))

    def test_06_intermediate_stage_keeps_no_layers(self):
        """Test06 collect_layers=False updates the ROOT but writes no
        layer files for an intermediate multi-stage build."""
        self._write(self.context + "/a.txt", "a")
        layers_before = set(os.listdir(self.localrepo.layersdir))
        builder = self._build([("COPY", "a.txt /a.txt")],
                              collect_layers=False)
        self.assertEqual(builder.stage_layers, [])
        self.assertEqual(builder.stage_layer_files, [])
        self.assertEqual(set(os.listdir(self.localrepo.layersdir)),
                         layers_before)
        self.assertEqual(self._read(builder.container_root + "/a.txt"), "a")

    def test_07_commit_without_collected_layers(self):
        """Test07 a builder that collected no layers still commits the
        whole ROOT as a single layer (plain container commit, and images
        built before per-instruction layers)."""
        self._write(self.container_dir + "/ROOT/legacy.txt", "legacy")
        builder = self._builder()
        root = self._commit_and_create(builder, "legacy/image", "v1")
        self.assertEqual(self._read(root + "/legacy.txt"), "legacy")
        self.assertTrue(self.localrepo.cd_imagerepo("legacy/image", "v1"))
        ancestry = self.localrepo.load_json("ancestry")
        self.assertEqual(len(ancestry), 1)
        (container_json, layer_files) = self.localrepo.get_image_attributes()
        self.assertEqual(len(layer_files), 1)
        self.assertEqual(container_json["id"], ancestry[0])
        self.assertEqual(len(container_json["rootfs"]["diff_ids"]), 1)

    def test_08_fifo_and_socket(self):
        """Test08 a layer keeps fifos, skips sockets (they cannot be
        tarred rootless) instead of failing the build."""
        self._write(self.context + "/a.txt", "a")
        builder = self._build([("COPY", "a.txt /a.txt")])
        before = builder._snapshot(builder.container_root)
        os.mkfifo(builder.container_root + "/fifo")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.bind(builder.container_root + "/sock")
        after = builder._snapshot(builder.container_root)
        (layer_id, layer_file) = builder._write_layer(before, after)
        self.assertTrue(layer_id)
        with tarfile.open(layer_file) as tarf:
            names = tarf.getnames()
        self.assertIn("./fifo", names)
        self.assertNotIn("./sock", names)
        builder.stage_layers.append(layer_id)
        builder.stage_layer_files.append(layer_file)
        root = self._commit_and_create(builder)
        self.assertTrue(stat.S_ISFIFO(os.lstat(root + "/fifo").st_mode))

    def test_09_hardlink_in_layer(self):
        """Test09 two hardlinked paths added by one layer stay linked
        after the image is created."""
        builder = self._build([])
        before = builder._snapshot(builder.container_root)
        self._write(builder.container_root + "/a.txt", "a")
        os.link(builder.container_root + "/a.txt",
                builder.container_root + "/hl.txt")
        after = builder._snapshot(builder.container_root)
        (layer_id, layer_file) = builder._write_layer(before, after)
        with tarfile.open(layer_file) as tarf:
            self.assertIn("./hl.txt", tarf.getnames())
        builder.stage_layers.append(layer_id)
        builder.stage_layer_files.append(layer_file)
        root = self._commit_and_create(builder)
        self.assertEqual(os.stat(root + "/a.txt").st_ino,
                         os.stat(root + "/hl.txt").st_ino)


    def test_10_base_filesystem_is_preserved(self):
        """Test10 a non-empty FROM filesystem is kept as the bottom layer,
        a create of the built image has the base files and the build ones."""
        os.makedirs(self.container_dir + "/ROOT/etc")
        self._write(self.container_dir + "/ROOT/etc/base.conf", "base")
        self._write(self.context + "/a.txt", "a")
        builder = self._build([("COPY", "a.txt /a.txt")])
        self.assertEqual(len(builder.stage_layers), 2)
        root = self._commit_and_create(builder)
        self.assertEqual(self._read(root + "/etc/base.conf"), "base")
        self.assertEqual(self._read(root + "/a.txt"), "a")


if __name__ == '__main__':
    main()

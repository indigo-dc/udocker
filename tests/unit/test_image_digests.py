#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: image registry digests

Covers the digest persisted in the image tag directory after a pull,
`images --digests`, the Digest field of the json/template records, the
RepoDigests of `inspect`, and the compat shim on `images --digests/--tree`.
"""

import json
import os
import shutil
import tempfile
from unittest import TestCase, main
from unittest.mock import patch

from udocker import compat
from udocker.cli import UdockerCLI
from udocker.cmdparser import CmdParser
from udocker.config import Config
from udocker.container.localrepo import LocalRepository
from udocker.docker import DockerIoAPI

DIGEST = "sha256:" + "a1" * 32
DIGEST2 = "sha256:" + "b2" * 32
REASON = ("multi-platform image trees need manifest lists; "
          "udocker images are single-platform")


class ImageDigestTestCase(TestCase):
    """Registry digest of images in a temporary local repository"""

    def setUp(self):
        Config().getconf()
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        self.repo = LocalRepository(self.base)
        self.assertTrue(self.repo.create_repo())

    def _add_image(self, imagerepo, tag, digest=""):
        """Create an image tag directory, with the digest file if given"""
        self.repo.setup_imagerepo(imagerepo)
        self.assertTrue(self.repo.setup_tag(tag))
        self.assertTrue(self.repo.set_version("v2"))
        if digest:
            with open(os.path.join(self.repo.cur_tagdir, "digest"),
                      "w") as filep:
                filep.write(digest)
        return self.repo.cur_tagdir

    def _cli(self):
        with patch('udocker.cli.DockerIoAPI'), \
                patch('udocker.cli.LocalFileAPI'), \
                patch('udocker.cli.KeyStore'):
            return UdockerCLI(self.repo)

    def _run_images(self, *args):
        cli = self._cli()
        cmdp = CmdParser()
        cmdp.parse(["udocker", "images"] + list(args))
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_images(cmdp), 0)
        return [str(call.args[0]) for call in
                mock_msg.return_value.out.call_args_list]

    @staticmethod
    def _line_starting_with(out, prefix):
        for line in out:
            if line.startswith(prefix + " "):
                return line
        return ""

    def test_01_row_digest(self):
        """Test01 the image row carries the digest or <none>"""
        self._add_image("alpine", "latest", DIGEST)
        self._add_image("busybox", "1.36")
        cli = self._cli()
        self.assertEqual(cli._image_row("alpine", "latest")["digest"], DIGEST)
        self.assertEqual(cli._image_row("busybox", "1.36")["digest"],
                         "<none>")

    def test_02_images_digests_table(self):
        """Test02 --digests adds the DIGEST column between TAG and ID"""
        self._add_image("alpine", "latest", DIGEST)
        self._add_image("busybox", "1.36")
        out = self._run_images()
        self.assertEqual(" ".join(out[0].split()),
                         "REPOSITORY TAG IMAGE ID CREATED SIZE")
        out = self._run_images("--digests")
        self.assertEqual(" ".join(out[0].split()),
                         "REPOSITORY TAG DIGEST IMAGE ID CREATED SIZE")
        self.assertIn(DIGEST, self._line_starting_with(out, "alpine"))
        self.assertEqual(
            self._line_starting_with(out, "busybox").split()[:3],
            ["busybox", "1.36", "<none>"])

    def test_03_json_and_template_digest(self):
        """Test03 json and --format '{{.Digest}}' carry the digest"""
        self._add_image("alpine", "latest", DIGEST)
        self._add_image("busybox", "1.36")
        records = {}
        for line in self._run_images("--format", "json"):
            record = json.loads(line)
            records[record["Repository"]] = record
        self.assertEqual(records["alpine"]["Digest"], DIGEST)
        self.assertEqual(records["busybox"]["Digest"], "<none>")
        out = self._run_images("--format", "{{.Digest}}")
        self.assertIn(DIGEST, out)
        self.assertIn("<none>", out)

    def test_04_localrepo_get_image_digest(self):
        """Test04 the helper returns the stored digest, empty when unusable"""
        tag_dir = self._add_image("alpine", "latest", DIGEST)
        self.assertEqual(self.repo.get_image_digest("alpine", "latest"),
                         DIGEST)
        self.assertEqual(self.repo.get_image_digest("alpine", "missing"), "")
        self.assertEqual(self.repo.get_image_digest("nope", "latest"), "")
        with open(os.path.join(tag_dir, "digest"), "w") as filep:
            filep.write("garbage")
        self.assertEqual(self.repo.get_image_digest("alpine", "latest"), "")

    @patch('udocker.docker.Msg')
    @patch.object(DockerIoAPI, 'is_v2', return_value=True)
    def test_05_pull_persists_digest(self, dummy_is_v2, dummy_msg):
        """Test05 a v2 pull stores the registry digest in the tag dir"""
        with patch('udocker.docker.GetURL'):
            doia = DockerIoAPI(self.repo)
        layer = os.path.join(self.base, "layer.tar")
        with open(layer, "w") as filep:
            filep.write("layer")
        digests = {"latest": DIGEST, "3.19": DIGEST2}

        def fake_get_v2(imagerepo, tag, platform=""):
            """Simulate a successful v2 manifest and layer download"""
            self.assertTrue(self.repo.setup_tag(tag))
            doia.pull_digest = digests[tag]
            return [layer]

        doia.get_v2 = fake_get_v2
        doia.pull_quiet = True
        for tag in ("latest", "3.19"):         # what --all-tags loops over
            self.assertEqual(doia.get("alpine", tag), [layer])
            digest_file = os.path.join(self.base, "repos", "alpine", tag,
                                       "digest")
            with open(digest_file) as filep:
                self.assertEqual(filep.read(), digests[tag])
            self.assertEqual(self.repo.get_image_digest("alpine", tag),
                             digests[tag])

    def test_06_v1_pull_writes_no_digest(self):
        """Test06 a v1 pull has no digest, so no digest file is written"""
        with patch('udocker.docker.GetURL'):
            doia = DockerIoAPI(self.repo)
        layer = os.path.join(self.base, "layer.tar")
        with open(layer, "w") as filep:
            filep.write("layer")
        doia.get_v1 = lambda imagerepo, tag: [layer]
        with patch.object(DockerIoAPI, 'is_v2', return_value=False), \
                patch('udocker.docker.Msg'):
            self.assertEqual(doia.get("alpine", "latest"), [layer])
        tag_dir = os.path.join(self.base, "repos", "alpine", "latest")
        self.assertFalse(os.path.exists(os.path.join(tag_dir, "digest")))

    def test_07_inspect_repo_digests(self):
        """Test07 inspect RepoDigests is repo@digest when known"""
        self._add_image("alpine", "latest", DIGEST)
        self._add_image("busybox", "1.36")
        cli = self._cli()
        cmdp = CmdParser()
        cmdp.parse(["udocker", "inspect", "alpine:latest", "busybox:1.36"])
        with patch('udocker.cli.Msg') as mock_msg:
            self.assertEqual(cli.do_inspect(cmdp), 0)
        data = json.loads(mock_msg.return_value.out.call_args[0][0])
        self.assertEqual(data[0]["RepoDigests"], ["alpine@" + DIGEST])
        self.assertEqual(data[1]["RepoDigests"], [])

    def test_08_compat_digests_and_tree(self):
        """Test08 --digests reaches the command, --tree is refused"""
        (argv, refusal, page) = compat.rewrite(
            ["udocker", "images", "--digests"])
        self.assertIsNone(refusal)
        self.assertEqual(page, "images")
        self.assertIn("--digests", argv)
        self.assertEqual(compat.policy("images", "--digests"), "supported")
        self.assertEqual(compat.policy("image ls", "--digests"), "supported")

        for page in ("images", "image ls", "image list"):
            (dummy, refusal, found_page) = compat.rewrite(
                ["udocker"] + page.split() + ["--tree"])
            self.assertTrue(refusal, page)
            self.assertIn("--tree", refusal)
            self.assertIn(REASON, refusal)
            self.assertEqual(found_page, page)
            self.assertEqual(compat.policy(page, "--tree"), "refused")

        cli = self._cli()
        cmdp = CmdParser()
        cmdp.parse(compat.rewrite(["udocker", "images", "--digests"])[0])
        with patch('udocker.cli.Msg'):
            self.assertEqual(cli.do_images(cmdp), 0)
        self.assertEqual(cmdp.missing_options(), [])


if __name__ == '__main__':
    main()

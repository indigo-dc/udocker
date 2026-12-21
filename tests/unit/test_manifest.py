#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: local manifest lists and the registry half of them
"""

import io
import json
import os
import shutil
import tempfile
from unittest import TestCase, main
from unittest.mock import patch

from udocker import manifest
from udocker.docker import DockerIoAPI


class FakeCurl(object):
    """Minimal stand-in for GetURL: only the status code is needed"""

    def __init__(self, status=200):
        self.status = status

    def get_status_code(self, dummy):
        """Return the canned status code"""
        return self.status


class FakeHeader(object):
    """Response headers as the udocker curl wrapper exposes them"""

    def __init__(self, data):
        self.data = data


class ManifestStoreTestCase(TestCase):
    """Local manifest list storage, descriptors and annotations"""

    def setUp(self):
        self.topdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.topdir)

    def test_01_store_roundtrip(self):
        """Test01 a manifest list survives save and load"""
        entry = manifest.descriptor("sha256:aaa", 123,
                                    platform={"architecture": "amd64",
                                              "os": "linux"})
        data = manifest.new_list([entry])
        path = manifest.save(self.topdir, "myrepo/tool", "multi", data)
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(manifest.load(self.topdir, "myrepo/tool", "multi"),
                         data)
        self.assertTrue(manifest.remove(self.topdir, "myrepo/tool", "multi"))
        self.assertIsNone(manifest.load(self.topdir, "myrepo/tool", "multi"))
        self.assertFalse(manifest.remove(self.topdir, "myrepo/tool",
                                         "multi"))

    def test_02_invalid_names(self):
        """Test02 names that would escape the manifests directory are refused"""
        for imagerepo in ("../escape", "a/../../b", "", "a//b"):
            with self.assertRaises(ValueError):
                manifest.store_dir(self.topdir, imagerepo, "v1")
        for tag in ("", "../v1", "a/b"):
            with self.assertRaises(ValueError):
                manifest.store_dir(self.topdir, "repo/img", tag)

    def test_03_platform_and_descriptor(self):
        """Test03 platform comes from the image config, defaults are applied"""
        config = {"architecture": "arm", "os": "linux", "variant": "v7",
                  "os.version": "10.0", "os.features": ["sse4"],
                  "config": {"Env": []}}
        self.assertEqual(manifest.platform_from_config(config),
                         {"architecture": "arm", "os": "linux",
                          "os.version": "10.0",
                          "os.features": ["sse4"], "variant": "v7"})
        self.assertEqual(manifest.platform_from_config({}), {})
        self.assertEqual(manifest.platform_from_config(None), {})
        entry = manifest.descriptor("sha256:aaa", "7")
        self.assertEqual(entry["size"], 7)
        self.assertEqual(entry["mediaType"], manifest.MANIFEST_TYPE)
        self.assertNotIn("platform", entry)

    def test_04_add_find_annotate(self):
        """Test04 descriptors are deduplicated and can be annotated"""
        data = manifest.new_list()
        self.assertTrue(manifest.add_descriptor(
            data, manifest.descriptor("sha256:aaa", 1)))
        self.assertFalse(manifest.add_descriptor(
            data, manifest.descriptor("sha256:aaa", 1)))
        self.assertTrue(manifest.add_descriptor(
            data, manifest.descriptor("sha256:bbb", 2)))
        self.assertEqual(len(data["manifests"]), 2)
        self.assertEqual(manifest.find_descriptor(data, "sha256:bbb")
                         ["digest"], "sha256:bbb")
        self.assertIsNone(manifest.find_descriptor(data, "sha256:ccc"))
        self.assertTrue(manifest.annotate(
            data, "sha256:aaa",
            {"architecture": "arm", "variant": "v7", "os": "",
             "os.features": []}))
        platform = manifest.find_descriptor(data, "sha256:aaa")["platform"]
        self.assertEqual(platform, {"architecture": "arm", "variant": "v7"})
        self.assertFalse(manifest.annotate(data, "sha256:ccc",
                                           {"os": "linux"}))

    def test_05_is_list(self):
        """Test05 both docker lists and OCI indexes are recognised"""
        self.assertTrue(manifest.is_list({"manifests": []}))
        self.assertTrue(manifest.is_list(
            {"mediaType": manifest.OCI_INDEX_TYPE}))
        self.assertFalse(manifest.is_list({"layers": []}))
        self.assertFalse(manifest.is_list(None))


class ManifestFetchTestCase(TestCase):
    """The registry half: manifest digest/size/media type and config blob"""

    def setUp(self):
        with patch('udocker.docker.GetURL'):
            self.api = DockerIoAPI(None)
        self.api.registry_url = "https://registry.example"
        self.api.curl = FakeCurl(200)
        self.requests = []

    def _transport(self, status=200, body=b"{}", headers=None):
        response = FakeHeader(dict(
            {"X-ND-HTTPSTATUS": "HTTP/1.1 200 OK"},
            **(headers or {})))
        self.api._get_url = \
            lambda url, **kwargs: (response, io.BytesIO(body))
        self.requests.append("transport")

    def test_06_manifest_info(self):
        """Test06 digest, size and media type come from the raw response"""
        payload = json.dumps({"schemaVersion": 2,
                              "mediaType": manifest.MANIFEST_TYPE,
                              "config": {"digest": "sha256:ccc"}}).encode()
        self._transport(body=payload, headers={
            "docker-content-digest": "sha256:aaa",
            "content-type": "application/vnd.docker.distribution."
                            "manifest.v2+json"})
        (digest, size, media_type, data) = self.api.get_manifest_info(
            "myrepo/tool", "amd64")
        self.assertEqual(digest, "sha256:aaa")
        self.assertEqual(size, len(payload))
        self.assertEqual(media_type, manifest.MANIFEST_TYPE)
        self.assertEqual(data["config"]["digest"], "sha256:ccc")

    def test_07_manifest_digest_fallback(self):
        """Test07 without Docker-Content-Digest the raw bytes are hashed"""
        import hashlib
        payload = b'{"schemaVersion": 2}'
        self._transport(body=payload, headers={
            "content-type": "application/vnd.oci.image.manifest.v1+json"})
        (digest, size, media_type, data) = self.api.get_manifest_info(
            "myrepo/tool", "amd64")
        self.assertEqual(digest, "sha256:" +
                         hashlib.sha256(payload).hexdigest())
        self.assertEqual(size, len(payload))
        self.assertEqual(media_type, manifest.OCI_MANIFEST_TYPE)
        self.assertEqual(data, {"schemaVersion": 2})

    def test_08_manifest_missing(self):
        """Test08 a missing manifest is reported, not raised"""
        self.api.curl = FakeCurl(404)
        self._transport(body=b"", headers={})
        with patch('udocker.docker.Msg'):
            self.assertEqual(self.api.get_manifest_info("repo/img", "v1"),
                             (None, 0, "", {}))

    def test_09_image_config(self):
        """Test09 the config blob is fetched and parsed"""
        body = json.dumps({"architecture": "amd64",
                           "os": "linux"}).encode()
        self._transport(body=body)
        self.assertEqual(self.api.get_image_config("repo/img",
                                                    "sha256:ccc"),
                         {"architecture": "amd64", "os": "linux"})
        self.api.curl = FakeCurl(404)
        self._transport(body=b"")
        with patch('udocker.docker.Msg'):
            self.assertEqual(self.api.get_image_config("repo/img",
                                                        "sha256:ccc"), {})


if __name__ == '__main__':
    main()

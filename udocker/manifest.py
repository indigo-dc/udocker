# -*- coding: utf-8 -*-
"""Local manifest lists (docker manifest create/annotate/push/rm).

Docker keeps its manifest lists in the client configuration directory; a
rootless udocker keeps them in the repository instead, under
manifests/<repo>/<tag>/, next to the images and with no daemon or /etc/docker
involvement.

A list always references the exact bytes stored in the registry, so the
descriptor digests and sizes come from the registry response, never from the
locally re-serialised image manifest.  Format of manifests/<repo>/<tag>/
manifest.json:

    {"schemaVersion": 2,
     "mediaType": "application/vnd.docker.distribution.manifest.list.v2+json",
     "manifests": [{"mediaType":  ...,
                    "size":       N,
                    "digest":     "sha256:...",
                    "platform":   {"architecture": ..., "os": ...}}]}
"""

import json
import os
import shutil

MANIFEST_TYPE = "application/vnd.docker.distribution.manifest.v2+json"
LIST_TYPE = "application/vnd.docker.distribution.manifest.list.v2+json"
OCI_MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX_TYPE = "application/vnd.oci.image.index.v1+json"

LIST_NAME = "manifest.json"

# keys of the OCI image config / platform object of a manifest list entry
PLATFORM_KEYS = ("architecture", "os", "os.version", "os.features", "variant")


def store_dir(topdir, imagerepo, tag):
    """Directory holding the local manifest list of one reference"""
    parts = str(imagerepo or "").split("/")
    if not imagerepo or any(item in ("", ".", "..") for item in parts):
        raise ValueError("invalid image repository: %r" % (imagerepo,))
    tag = str(tag or "")
    if not tag or "/" in tag or tag in (".", ".."):
        raise ValueError("invalid image tag: %r" % (tag,))
    return os.path.join(topdir, "manifests", *(parts + [tag]))


def store_path(topdir, imagerepo, tag):
    """Path of the manifest.json of a local manifest list"""
    return os.path.join(store_dir(topdir, imagerepo, tag), LIST_NAME)


def load(topdir, imagerepo, tag):
    """Load a local manifest list, None when it does not exist"""
    try:
        path = store_path(topdir, imagerepo, tag)
    except ValueError:
        return None
    try:
        with open(path, "r") as filep:
            data = json.load(filep)
    except (IOError, OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("manifests"),
                                                    list):
        return None
    return data


def save(topdir, imagerepo, tag, manifest_list):
    """Store a manifest list locally, atomically"""
    path = store_path(topdir, imagerepo, tag)
    directory = os.path.dirname(path)
    try:
        if not os.path.isdir(directory):
            os.makedirs(directory)
        temporary = path + ".tmp"
        with open(temporary, "w") as filep:
            json.dump(manifest_list, filep)
            filep.flush()
            os.fsync(filep.fileno())
        os.replace(temporary, path)
    except (IOError, OSError, ValueError, TypeError) as error:
        raise ValueError("cannot store the manifest list: %s" % (error,))
    return path


def remove(topdir, imagerepo, tag):
    """Delete a local manifest list, False when it does not exist"""
    try:
        directory = store_dir(topdir, imagerepo, tag)
    except ValueError:
        return False
    if not os.path.isdir(directory):
        return False
    try:
        shutil.rmtree(directory)
    except (IOError, OSError):
        return False
    return True


def platform_from_config(config):
    """Platform entry of a manifest list from an image config object"""
    platform = {}
    if not isinstance(config, dict):
        return platform
    for key in PLATFORM_KEYS:
        value = config.get(key)
        if value in (None, "", [], ()):
            continue
        platform[key] = value
    return platform


def descriptor(digest, size, media_type=None, platform=None):
    """One entry of a manifest list"""
    entry = {
        "mediaType": str(media_type or MANIFEST_TYPE),
        "size": int(size or 0),
        "digest": str(digest),
    }
    if platform:
        entry["platform"] = platform
    return entry


def new_list(descriptors=None, media_type=LIST_TYPE):
    """An empty manifest list with the given entries"""
    return {
        "schemaVersion": 2,
        "mediaType": str(media_type),
        "manifests": list(descriptors or []),
    }


def find_descriptor(manifest_list, digest):
    """Entry of a manifest list with this digest, None when absent"""
    for entry in (manifest_list or {}).get("manifests") or []:
        if isinstance(entry, dict) and entry.get("digest") == digest:
            return entry
    return None


def add_descriptor(manifest_list, entry):
    """Append an entry unless its digest is already listed"""
    if not isinstance(manifest_list, dict):
        return False
    entries = manifest_list.setdefault("manifests", [])
    if find_descriptor(manifest_list, entry.get("digest")) is not None:
        return False
    entries.append(entry)
    return True


def annotate(manifest_list, digest, values):
    """Set platform fields of one entry, False when the digest is absent"""
    entry = find_descriptor(manifest_list, digest)
    if entry is None:
        return False
    platform = entry.get("platform")
    if not isinstance(platform, dict):
        platform = {}
    for key, value in values.items():
        if value in (None, "", [], ()):
            continue
        platform[key] = value
    if platform:
        entry["platform"] = platform
    return True


def is_list(manifest):
    """Is a manifest object a manifest list / image index"""
    if not isinstance(manifest, dict):
        return False
    if isinstance(manifest.get("manifests"), list):
        return True
    return manifest.get("mediaType") in (LIST_TYPE, OCI_INDEX_TYPE)

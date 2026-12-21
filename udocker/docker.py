# -*- coding: utf-8 -*-
"""Docker API integration"""

import os
import sys
import re
import gzip
import base64
import hashlib
import json

try:
    import ssl
except ImportError:
    ssl = None

try:
    from urllib.request import Request, build_opener, HTTPSHandler
    from urllib.error import HTTPError, URLError
    from urllib.parse import urljoin, quote
except ImportError:
    from urllib2 import Request, build_opener, HTTPSHandler, HTTPError, URLError
    from urlparse import urljoin
    from urllib import quote

from udocker.config import Config
from udocker.msg import Msg
from udocker.commonlocalfile import CommonLocalFileApi
from udocker.helper.unique import Unique
from udocker.manifest import LIST_TYPE
from udocker.utils.fileutil import FileUtil
from udocker.utils.curl import GetURL
from udocker.utils.chksum import ChkSUM
from udocker.helper.hostinfo import HostInfo


class _MethodRequest(Request):
    """urllib Request with an explicit method on Python 2 and 3"""

    def __init__(self, url, data=None, headers=None, method=None):
        Request.__init__(self, url, data=data, headers=headers or {})
        self._method = method

    def get_method(self):
        """Return the explicitly requested HTTP method"""
        if self._method:
            return self._method
        return Request.get_method(self)


class RegistryUploader(object):
    """Docker Registry HTTP API v2 uploader.
    Uses only the Python standard library and needs no privileges.
    """

    MANIFEST_TYPE = "application/vnd.docker.distribution.manifest.v2+json"
    CONFIG_TYPE = "application/vnd.docker.container.image.v1+json"
    LAYER_TAR = "application/vnd.docker.image.rootfs.diff.tar"
    LAYER_TAR_GZ = "application/vnd.docker.image.rootfs.diff.tar.gzip"

    def __init__(self, registry_url, auth_token, insecure=False):
        self.registry_url = str(registry_url).rstrip("/")
        self.auth_token = auth_token
        self.insecure = insecure
        self.timeout = Config.conf['timeout']

    def _open(self, request, timeout=None):
        """Open a request honouring the insecure TLS setting"""
        if timeout is None:
            timeout = self.timeout
        handlers = []
        if self.insecure and ssl is not None:
            try:
                context = ssl._create_unverified_context()
                handlers.append(HTTPSHandler(context=context))
            except AttributeError:
                pass
        opener = build_opener(*handlers)
        return opener.open(request, timeout=timeout)

    @staticmethod
    def _response(response):
        """Read status, headers and body from a response object"""
        code = getattr(response, "getcode", lambda: 0)()
        if not code:
            code = getattr(response, "code", 0)
        headers = {}
        try:
            for (key, value) in response.headers.items():
                headers[key.lower()] = value
        except AttributeError:
            pass
        body = response.read()
        try:
            response.close()
        except AttributeError:
            pass
        return (code, headers, body)

    def _request(self, method, url, data=None, size=None, headers=None):
        """Perform an HTTP request and return (code, headers, body)"""
        request = _MethodRequest(url, data=data, headers=headers or {},
                                 method=method)
        if size is not None:
            request.add_header("Content-Length", str(size))
        try:
            response = self._open(request)
        except HTTPError as error:
            return self._response(error)
        except (URLError, IOError, OSError) as error:
            Msg().err("Error: registry request failed:", str(error))
            return (0, {}, b"")
        return self._response(response)

    def auth_header(self, remoterepo):
        """Obtain an Authorization header value with push scope"""
        (code, headers, dummy) = self._request(
            "GET", self.registry_url + "/v2/")
        challenge = headers.get("www-authenticate", "")
        if code == 200 or "realm" not in challenge:
            return ""
        if challenge.lower().startswith("basic"):
            return "Basic " + self.auth_token if self.auth_token else ""
        (dummy, auth_data) = challenge.rsplit(" ", 1)
        fields = {}
        for field in auth_data.split(","):
            pair = field.split("=", 1)
            if len(pair) == 2:
                fields[pair[0].strip()] = pair[1].strip().strip('"')
        realm = fields.get("realm", "")
        if not realm:
            return ""
        url = realm + "?scope=repository:" + quote(remoterepo) + ":pull,push"
        if fields.get("service"):
            url += "&service=" + quote(fields["service"])
        request = _MethodRequest(url, method="GET")
        if self.auth_token:
            request.add_header("Authorization", "Basic " + self.auth_token)
        try:
            response = self._open(request, timeout=30)
        except HTTPError as error:
            Msg().err("Error: registry authentication failed:",
                      str(error.code))
            return ""
        except (URLError, IOError, OSError) as error:
            Msg().err("Error: registry authentication failed:", str(error))
            return ""
        (dummy, dummy, body) = self._response(response)
        token = {}
        try:
            token = json.loads(body.decode())
        except (ValueError, AttributeError):
            pass
        token = token.get("token") or token.get("access_token") or ""
        return "Bearer " + token if token else ""

    def blob_exists(self, remoterepo, digest, auth):
        """Check whether a blob is already present in the registry"""
        headers = {}
        if auth:
            headers["Authorization"] = auth
        (code, dummy, dummy) = self._request(
            "HEAD",
            self.registry_url + "/v2/" + remoterepo + "/blobs/" + digest,
            headers=headers)
        return code == 200

    def upload_blob(self, remoterepo, digest, auth,
                    filename=None, data=None):
        """Upload a layer or config blob using the chunked upload API"""
        if filename is not None:
            size = FileUtil(filename).size()
            data = open(filename, "rb")
        else:
            size = len(data)
        try:
            headers = {}
            if auth:
                headers["Authorization"] = auth
            (code, resp_headers, dummy) = self._request(
                "POST",
                self.registry_url + "/v2/" + remoterepo + "/blobs/uploads/",
                headers=headers)
            if code not in (201, 202):
                Msg().err("Error: starting blob upload:", code)
                return False
            location = resp_headers.get("location", "")
            if not location:
                Msg().err("Error: blob upload location missing")
                return False
            location = urljoin(self.registry_url + "/", location)

            headers = {"Content-Type": "application/octet-stream"}
            if auth:
                headers["Authorization"] = auth
            (code, resp_headers, dummy) = self._request(
                "PATCH", location, data=data, size=size, headers=headers)
            if code not in (201, 202):
                Msg().err("Error: uploading blob data:", code)
                return False
            location = resp_headers.get("location", "") or location
            location = urljoin(self.registry_url + "/", location)

            separator = "&" if "?" in location else "?"
            headers = {}
            if auth:
                headers["Authorization"] = auth
            (code, dummy, body) = self._request(
                "PUT", location + separator + "digest=" + quote(digest),
                headers=headers)
            if code not in (201, 202):
                Msg().err("Error: completing blob upload:", code,
                          str(body)[:200])
                return False
            return True
        finally:
            if filename is not None:
                data.close()

    def put_manifest(self, remoterepo, tag, manifest, auth, media_type=None):
        """Upload an image manifest or a manifest list"""
        data = json.dumps(manifest).encode("utf-8")
        headers = {"Content-Type": media_type or self.MANIFEST_TYPE}
        if auth:
            headers["Authorization"] = auth
        (code, dummy, body) = self._request(
            "PUT",
            self.registry_url + "/v2/" + remoterepo + "/manifests/" + tag,
            data=data, size=len(data), headers=headers)
        if code not in (201, 202):
            Msg().err("Error: uploading manifest:", code, str(body)[:200])
            return False
        return True

    @staticmethod
    def layer_media_type(filename):
        """Return the media type of a layer tar, gzip or plain"""
        try:
            with open(filename, "rb") as filep:
                magic = filep.read(2)
        except (IOError, OSError):
            return RegistryUploader.LAYER_TAR
        if magic == b"\x1f\x8b":
            return RegistryUploader.LAYER_TAR_GZ
        return RegistryUploader.LAYER_TAR

    @staticmethod
    def file_digest(filename):
        """Return the sha256 digest of a file"""
        digest = hashlib.sha256()
        with open(filename, "rb") as filep:
            while True:
                chunk = filep.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return "sha256:" + digest.hexdigest()

    @staticmethod
    def diff_id(filename):
        """Return the uncompressed sha256 digest of a layer file"""
        digest = hashlib.sha256()
        with open(filename, "rb") as filep:
            magic = filep.read(2)
        if magic == b"\x1f\x8b":
            filep = gzip.open(filename, "rb")
        else:
            filep = open(filename, "rb")
        try:
            while True:
                chunk = filep.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        finally:
            filep.close()
        return "sha256:" + digest.hexdigest()


def _pull_layer_line(layer_id, status):
    """Docker style pull transcript line with the 12 hex short layer id"""
    layer_id = str(layer_id)
    if layer_id.startswith("sha256:"):
        layer_id = layer_id[len("sha256:"):]
    return "%s: %s" % (layer_id[:12], status)


class DockerIoAPI(object):
    """Class to encapsulate the access to the Docker Hub service
    Allows to search and download images from Docker Hub
    """

    def __init__(self, localrepo):
        self.index_url = Config.conf['dockerio_index_url']
        self.registry_url = Config.conf['dockerio_registry_url']
        self.v1_auth_header = ""
        self.v2_auth_header = ""
        self.v2_auth_token = ""
        self.localrepo = localrepo
        self.curl = GetURL()
        self.search_pause = True
        self.search_page = 0
        self.search_ended = False
        self.pull_quiet = False
        self.pull_digest = ""
        self.pull_fetched = False

    def set_proxy(self, http_proxy):
        """Select a socks http proxy for API access and file download"""
        self.curl.set_proxy(http_proxy)

    def set_registry(self, registry_url):
        """Change docker registry url"""
        self.registry_url = registry_url

    def set_index(self, index_url):
        """Change docker index url"""
        self.index_url = index_url

    # ARCHNEW
    def is_repo_name(self, imagerepo):
        """Check if name matches authorized characters for a docker repo"""
        if imagerepo and re.match("^[a-zA-Z0-9][a-zA-Z0-9-_./:]+$", imagerepo):
            return True
        return False

    # ARCHNEW
    def is_layer_name(self, layername):
        """Check if name matches authorized characters for a docker layer"""
        if layername and re.match(
                "^[a-zA-Z0-9][a-zA-Z0-9-_./]*"
                "@sha256:[a-f0-9]{64}$", layername):
            return True
        return False

    def _get_url(self, *args, **kwargs):
        """Encapsulates the call to GetURL.get() so that authentication
        for v1 and v2 repositories can be treated differently.
        Example:
             _get_url(url, ctimeout=5, timeout=5, header=[]):
        """
        url = str(args[0])
        if "RETRY" not in kwargs:
            kwargs["RETRY"] = 3
        if "FOLLOW" not in kwargs:
            kwargs["FOLLOW"] = 3
        kwargs["RETRY"] -= 1
        (hdr, buf) = self.curl.get(*args, **kwargs)
        Msg().out("Debug: header: %s" % hdr.data, l=Msg.DBG)
        Msg().out("Debug: buffer: %s" % buf.getvalue(), l=Msg.DBG)
        status_code = self.curl.get_status_code(hdr.data["X-ND-HTTPSTATUS"])
        if status_code == 200:
            return (hdr, buf)
        if not kwargs["RETRY"]:
            hdr.data["X-ND-CURLSTATUS"] = 13  # Permission denied
            return (hdr, buf)
        auth_kwargs = kwargs.copy()
        if "location" not in hdr.data:
            kwargs["FOLLOW"] = 3
        if "location" in hdr.data and hdr.data['location']:
            if not kwargs["FOLLOW"]:
                hdr.data["X-ND-CURLSTATUS"] = 13
                return (hdr, buf)
            kwargs["FOLLOW"] -= 1
            args = [hdr.data['location']]
            if "header" in auth_kwargs:
                del auth_kwargs["header"]
        elif status_code == 401:
            if "www-authenticate" in hdr.data:
                www_authenticate = hdr.data["www-authenticate"]
                if "realm" not in www_authenticate:
                    return (hdr, buf)
                if 'error="insufficient_scope"' in www_authenticate:
                    return (hdr, buf)
                auth_header = ""
                if "/v2/" in url:
                    auth_header = self._get_v2_auth(www_authenticate,
                                                    kwargs["RETRY"])
                if "/v1/" in url:
                    auth_header = self._get_v1_auth(www_authenticate)
                # OCI and multiplatform, prevent removal of header attributes
                try:
                    auth_kwargs["header"].append(auth_header)
                except KeyError:
                    auth_kwargs.update({"header": [auth_header]})
        (hdr, buf) = self._get_url(*args, **auth_kwargs)
        return (hdr, buf)

    def _get_file(self, url, filename, cache_mode):
        """Get a file and check its size. Optionally enable other
        capabilities such as caching to check if the
        file already exists locally and whether its size is the
        same to avoid downloaded it again.
        """
        match = re.search("/([^/:]+):(\\S+)$", filename)
        if match:
            layer_f_chksum = ChkSUM().hash(filename, match.group(1))
            if layer_f_chksum == match.group(2):
                return True             # is cached skip download
            cache_mode = 0
        if self.curl.cache_support and cache_mode:
            if cache_mode == 1:
                (hdr, dummy) = self._get_url(url, nobody=1)
            elif cache_mode == 3:
                (hdr, dummy) = self._get_url(url, sizeonly=True)
            remote_size = self.curl.get_content_length(hdr)
            if remote_size == FileUtil(filename).size():
                return True             # is cached skip download
        else:
            remote_size = -1
        resume = False
        if filename.endswith("layer"):
            resume = True
        (hdr, dummy) = self._get_url(url, ofile=filename, resume=resume)
        if self.curl.get_status_code(hdr.data["X-ND-HTTPSTATUS"]) != 200:
            return False
        if remote_size == -1:
            remote_size = self.curl.get_content_length(hdr)
        if (remote_size != FileUtil(filename).size() and
                hdr.data["X-ND-CURLSTATUS"]):
            Msg().err("Error: file size mismatch:", filename,
                      remote_size, FileUtil(filename).size())
            return False
        return True

    def _split_fields(self, buf):
        """Split  fields, used in the web authentication"""
        all_fields = {}
        for field in buf.split(','):
            pair = field.split('=', 1)
            if len(pair) == 2:
                all_fields[pair[0]] = pair[1].strip('"')
        return all_fields

    def is_v1(self):
        """Check if registry is of type v1"""
        for prefix in ("/v1", "/v1/_ping"):
            (hdr, dummy) = self._get_url(self.index_url + prefix)
            try:
                if ("200" in hdr.data["X-ND-HTTPSTATUS"] or
                        "401" in hdr.data["X-ND-HTTPSTATUS"]):
                    return True
            except (KeyError, AttributeError, TypeError):
                pass
        return False

    def has_search_v1(self, url=None):
        """Check if registry has search capabilities in v1"""
        if url is None:
            url = self.index_url
        (hdr, dummy) = self._get_url(url + "/v1/search")
        try:
            if ("200" in hdr.data["X-ND-HTTPSTATUS"] or
                    "401" in hdr.data["X-ND-HTTPSTATUS"]):
                return True
        except (KeyError, AttributeError, TypeError):
            pass
        return False

    def get_v1_repo(self, imagerepo):
        """Get list of images in a repo from Docker Hub"""
        url = self.index_url + "/v1/repositories/" + imagerepo + "/images"
        Msg().out("Debug: repo url", url, l=Msg.DBG)
        (hdr, buf) = self._get_url(url, header=["X-Docker-Token: true"])
        try:
            self.v1_auth_header = "Authorization: Token " + \
                hdr.data["x-docker-token"]
            return hdr.data, json.loads(buf.getvalue().decode())
        except (IOError, OSError, AttributeError,
                ValueError, TypeError, KeyError):
            self.v1_auth_header = ""
            return hdr.data, []

    def _get_v1_auth(self, www_authenticate):
        """Authentication for v1 API"""
        if "Token" in www_authenticate:
            return self.v1_auth_header
        return ""

    def get_v1_image_tags(self, imagerepo, tags_only=False):
        """Get list of tags in a repo from Docker Hub"""
        (hdr_data, dummy) = self.get_v1_repo(imagerepo)
        try:
            endpoint = "http://" + hdr_data["x-docker-endpoints"]
        except KeyError:
            endpoint = self.index_url
        url = endpoint + "/v1/repositories/" + imagerepo + "/tags"
        Msg().out("Debug: tags url", url, l=Msg.DBG)
        (dummy, buf) = self._get_url(url)
        tags = []
        try:
            if tags_only:
                for tag in json.loads(buf.getvalue().decode()):
                    tags.append(tag["name"])
                return tags

            return json.loads(buf.getvalue().decode())
        except (IOError, OSError, AttributeError, ValueError, TypeError):
            return []

    def get_v1_image_tag(self, endpoint, imagerepo, tag):
        """Get list of tags in a repo from Docker Hub"""
        url = endpoint + "/v1/repositories/" + imagerepo + "/tags/" + tag
        Msg().out("Debug: tags url", url, l=Msg.DBG)
        (hdr, buf) = self._get_url(url)
        try:
            return (hdr.data, json.loads(buf.getvalue()).decode())
        except (IOError, OSError, AttributeError, ValueError, TypeError):
            return (hdr.data, [])

    def get_v1_image_ancestry(self, endpoint, image_id):
        """Get the ancestry which is an ordered list of layers"""
        url = endpoint + "/v1/images/" + image_id + "/ancestry"
        Msg().out("Debug: ancestry url", url, l=Msg.DBG)
        (hdr, buf) = self._get_url(url)
        try:
            return (hdr.data, json.loads(buf.getvalue().decode()))
        except (IOError, OSError, AttributeError, ValueError, TypeError):
            return (hdr.data, [])

    def get_v1_image_json(self, endpoint, layer_id):
        """Get the JSON metadata for a specific layer"""
        url = endpoint + "/v1/images/" + layer_id + "/json"
        Msg().out("Debug: json url", url, l=Msg.DBG)
        filename = self.localrepo.layersdir + '/' + layer_id + ".json"
        if self._get_file(url, filename, 0):
            self.localrepo.add_image_layer(filename)
            return True
        return False

    def get_v1_image_layer(self, endpoint, layer_id):
        """Get a specific layer data file (layer files are tarballs)"""
        url = endpoint + "/v1/images/" + layer_id + "/layer"
        Msg().out("Debug: layer url", url, l=Msg.DBG)
        filename = self.localrepo.layersdir + '/' + layer_id + ".layer"
        if self._get_file(url, filename, 3):
            self.localrepo.add_image_layer(filename)
            return True
        return False

    def _pull_line(self, text):
        """Print one pull transcript line unless --quiet was requested"""
        if not self.pull_quiet:
            Msg().out(text)

    def get_v1_layers_all(self, endpoint, layer_list):
        """Using a layer list download data and metadata files"""
        files = []
        if layer_list:
            for layer_id in reversed(layer_list):
                cached = FileUtil(self.localrepo.layersdir + '/' + layer_id +
                                  ".layer").size() > 0
                if not cached:
                    self._pull_line(_pull_layer_line(layer_id,
                                                     "Pulling fs layer"))
                    self._pull_line(_pull_layer_line(layer_id, "Downloading"))
                filesize = self.get_v1_image_json(endpoint, layer_id)
                if not filesize:
                    return []
                files.append(layer_id + ".json")
                filesize = self.get_v1_image_layer(endpoint, layer_id)
                if not filesize:
                    return []
                files.append(layer_id + ".layer")
                if not cached:
                    self._pull_line(_pull_layer_line(layer_id,
                                                     "Verifying Checksum"))
                    self._pull_line(_pull_layer_line(layer_id,
                                                     "Download complete"))
                    self._pull_line(_pull_layer_line(layer_id, "Extracting"))
                    self._pull_line(_pull_layer_line(layer_id,
                                                     "Pull complete"))
                    self.pull_fetched = True
        return files

    def _get_v2_auth(self, www_authenticate, retry):
        """Authentication for v2 API"""
        auth_header = ""
        (bearer, auth_data) = www_authenticate.rsplit(' ', 1)
        if bearer == "Bearer":
            auth_fields = self._split_fields(auth_data)
            if "realm" in auth_fields:
                auth_url = auth_fields["realm"] + '?'
                for (field, value) in auth_fields.items():
                    if field != "realm":
                        auth_url += field + '=' + value + '&'
                header = []
                if self.v2_auth_token:
                    header = ["Authorization: Basic %s" % self.v2_auth_token]
                (dummy, auth_buf) = self._get_url(auth_url, header=header,
                                                  RETRY=retry)
                token_buf = auth_buf.getvalue().decode()
                if token_buf and "token" in token_buf:
                    try:
                        auth_token = json.loads(token_buf)
                    except (IOError, OSError, AttributeError,
                            ValueError, TypeError):
                        return auth_header
                    auth_header = "Authorization: Bearer " + \
                        auth_token["token"]
                    self.v2_auth_header = auth_header
        # PR #126
        elif 'BASIC' in bearer or 'Basic' in bearer:
            auth_header = "Authorization: Basic %s" % self.v2_auth_token
            self.v2_auth_header = auth_header
        return auth_header

    def get_v2_login_token(self, username, password):
        """Get a login token from username and password"""
        if not (username and password):
            return ""
        try:
            userpass = ("%s:%s" % (username, password)).encode("utf-8")
            self.v2_auth_token = base64.b64encode(userpass).decode("ascii")
        except (KeyError, AttributeError, TypeError, ValueError, NameError):
            self.v2_auth_token = ""

        return self.v2_auth_token

    def set_v2_login_token(self, v2_auth_token):
        """Load previously created login token"""
        self.v2_auth_token = v2_auth_token

    def is_v2(self):
        """Check if registry is of type v2"""
        (hdr, dummy) = self._get_url(self.registry_url + "/v2/")
        try:
            if ("200" in hdr.data["X-ND-HTTPSTATUS"] or
                    "401" in hdr.data["X-ND-HTTPSTATUS"]):
                return True
        except (KeyError, AttributeError, TypeError):
            pass
        return False

    def has_search_v2(self, url=None):
        """Check if registry has search capabilities in v2"""
        if url is None:
            url = self.registry_url
        (hdr, dummy) = self._get_url(url + "/v2/search/repositories")
        try:
            if ("200" in hdr.data["X-ND-HTTPSTATUS"] or
                    "401" in hdr.data["X-ND-HTTPSTATUS"]):
                return True
        except (KeyError, AttributeError, TypeError):
            pass
        return False

    def get_v2_image_tags(self, imagerepo, tags_only=False):
        """Get list of tags in a repo from Docker Hub"""
        url = self.registry_url + "/v2/" + imagerepo + "/tags/list"
        Msg().out("Debug: tags url", url, l=Msg.DBG)
        (dummy, buf) = self._get_url(url)
        tags = []
        try:
            if tags_only:
                for tag in json.loads(buf.getvalue().decode())["tags"]:
                    tags.append(tag)
                return tags

            return json.loads(buf.getvalue().decode())
        except (IOError, OSError, AttributeError, ValueError, TypeError):
            return []

    def _get_v2_digest_from_image_index(self, image_index, platform):
        """Get OCI or docker manifest from an image index"""
        if isinstance(image_index, dict):
            index_list = image_index
        else:
            try:
                index_list = json.loads(image_index.decode())
            except (OSError, AttributeError, ValueError, TypeError):
                return ""
        (p_os, p_architecture, p_variant) = HostInfo().parse_platform(platform)
        try:
            for manifest in index_list["manifests"]:
                manifest_p = manifest["platform"]
                if (p_os and (manifest_p["os"]).lower() != p_os):
                    continue
                if (p_architecture and
                        (manifest_p["architecture"]).lower() != p_architecture):
                    continue
                if (p_variant and
                        (manifest_p["variant"]).lower() != p_variant):
                    continue
                return manifest["digest"]
        except (KeyError, AttributeError, ValueError, TypeError):
            pass
        return ""

    def get_v2_image_manifest(self, imagerepo, tag, platform=""):
        """API v2 Get the image manifest which contains JSON metadata
        that is common to all layers in this image tag
        """
        reqhdr = [
            'Accept: application/vnd.docker.distribution.manifest.v2+json',
            'Accept: application/vnd.docker.distribution.manifest.v1+prettyjws',
            'Accept: application/json',
            'Accept: application/vnd.docker.distribution.manifest.list.v2+json',
            'Accept: application/vnd.oci.image.manifest.v1+json',
            'Accept: application/vnd.oci.image.index.v1+json',
        ]
        url = self.registry_url + "/v2/" + imagerepo + "/manifests/" + tag
        Msg().out("Debug: manifest url", url, l=Msg.DBG)
        (hdr, buf) = self._get_url(url, header=reqhdr)

        try:
            content_type = hdr.data['content-type']
            if "application/json" in content_type:
                return (hdr.data, json.loads(buf.getvalue().decode()))
            if "docker.distribution.manifest.v1" in content_type:
                return (hdr.data, json.loads(buf.getvalue().decode()))
            if "docker.distribution.manifest.v2" in content_type:
                return (hdr.data, json.loads(buf.getvalue().decode()))
            if "oci.image.manifest.v1+json" in content_type:
                return (hdr.data, json.loads(buf.getvalue().decode()))
            if ("docker.distribution.manifest.list.v2" in content_type
                    or "oci.image.index.v1+json" in content_type):
                image_index = json.loads(buf.getvalue().decode())
                if not platform:
                    return (hdr.data, image_index)
                digest = self._get_v2_digest_from_image_index(image_index,
                                                              platform)
                if not digest:
                    Msg().err("no image found in manifest for platform (%s)" %
                              HostInfo().platform_to_str(platform))
                else:
                    return self.get_v2_image_manifest(imagerepo,
                                                      digest, platform)
        except (OSError, KeyError, AttributeError, ValueError, TypeError):
            pass
        return (hdr.data, {})

    def get_v2_image_layer(self, imagerepo, layer_id):
        """Get one image layer data file (tarball)"""
        url = self.registry_url + "/v2/" + imagerepo + \
            "/blobs/" + layer_id
        Msg().out("Debug: layer url", url, l=Msg.DBG)
        filename = self.localrepo.layersdir + '/' + layer_id
        if self._get_file(url, filename, 3):
            self.localrepo.add_image_layer(filename)
            return True
        return False

    def get_v2_layers_all(self, imagerepo, fslayers):
        """Get all layer data files belonging to a image tag"""
        files = []
        blob = ""
        if fslayers:
            for layer in reversed(fslayers):
                if "blobSum" in layer:
                    blob = layer["blobSum"]
                elif "digest" in layer:
                    blob = layer["digest"]
                cached = FileUtil(self.localrepo.layersdir + '/' +
                                  blob).size() > 0
                if not cached:
                    self._pull_line(_pull_layer_line(blob,
                                                     "Pulling fs layer"))
                    self._pull_line(_pull_layer_line(blob, "Downloading"))
                if not self.get_v2_image_layer(imagerepo, blob):
                    return []
                files.append(blob)
                if not cached:
                    self._pull_line(_pull_layer_line(blob,
                                                     "Verifying Checksum"))
                    self._pull_line(_pull_layer_line(blob,
                                                     "Download complete"))
                    self._pull_line(_pull_layer_line(blob, "Extracting"))
                    self._pull_line(_pull_layer_line(blob, "Pull complete"))
                    self.pull_fetched = True
        return files

    def get_v2(self, imagerepo, tag, platform=""):
        """Pull container with v2 API"""
        files = []
        (hdr_data, manifest) = self.get_v2_image_manifest(imagerepo, tag,
                                                          platform)
        status = self.curl.get_status_code(hdr_data["X-ND-HTTPSTATUS"])
        if status == 401:
            Msg().err("Error: manifest not found or not authorized")
            return []
        if status != 200:
            Msg().err("Error: pulling manifest:")
            return []
        self.pull_digest = str(
            self._header(hdr_data, "docker-content-digest") or "")
        if not manifest:
            Msg().err("no manifest for given image and platform")
            return []
        try:
            if not (self.localrepo.setup_tag(tag) and
                    self.localrepo.set_version("v2")):
                Msg().err("Error: setting localrepo v2 tag and version")
                return []
            self.localrepo.save_json("manifest", manifest)
            Msg().out("Debug: v2 layers: %s" % (imagerepo), l=Msg.DBG)
            if "fsLayers" in manifest:
                files = self.get_v2_layers_all(imagerepo,
                                               manifest["fsLayers"])
            elif "layers" in manifest:
                if "config" in manifest:
                    manifest["layers"].append(manifest["config"])
                files = self.get_v2_layers_all(imagerepo,
                                               manifest["layers"])
            else:
                Msg().err("Error: layers section missing in manifest")
        except (KeyError, AttributeError, IndexError, ValueError, TypeError):
            pass
        return files

    def _get_v1_id_from_tags(self, tags_obj, tag):
        """Get image id from array of tags"""
        if isinstance(tags_obj, dict):
            try:
                return tags_obj[tag]
            except KeyError:
                pass
        elif isinstance(tags_obj, list):
            try:
                for tag_dict in tags_obj:
                    if tag_dict["name"] == tag:
                        return tag_dict["layer"]
            except KeyError:
                pass
        return ""

    def _get_v1_id_from_images(self, images_array, short_id):
        """Get long image id from array of images using the short id"""
        try:
            for image_dict in images_array:
                if image_dict["id"][0:8] == short_id:
                    return image_dict["id"]
        except KeyError:
            pass
        return ""

    def get_v1(self, imagerepo, tag):
        """Pull container with v1 API"""
        Msg().out("Debug: v1 image id: %s" % (imagerepo), l=Msg.DBG)
        (hdr_data, images_array) = self.get_v1_repo(imagerepo)
        status = self.curl.get_status_code(hdr_data["X-ND-HTTPSTATUS"])
        if status == 401 or not images_array:
            Msg().err("Error: image not found or not authorized")
            return []
        try:
            endpoint = "http://" + hdr_data["x-docker-endpoints"]
        except KeyError:
            endpoint = self.index_url
        (tags_array) = self.get_v1_image_tags(endpoint, imagerepo)
        image_id = self._get_v1_id_from_tags(tags_array, tag)
        if not image_id:
            Msg().err("Error: image tag not found")
            return []
        if len(image_id) <= 8:
            image_id = self._get_v1_id_from_images(images_array, image_id)
            if not image_id:
                Msg().err("Error: image id not found")
                return []
        if not (self.localrepo.setup_tag(tag) and
                self.localrepo.set_version("v1")):
            Msg().err("Error: setting localrepo v1 tag and version")
            return []
        Msg().out("Debug: v1 ancestry", image_id, l=Msg.DBG)
        (dummy, ancestry) = self.get_v1_image_ancestry(endpoint, image_id)
        if not ancestry:
            Msg().err("Error: ancestry not found")
            return []
        self.localrepo.save_json("ancestry", ancestry)
        Msg().out("Debug: v1 layers", image_id, l=Msg.DBG)
        files = self.get_v1_layers_all(endpoint, ancestry)
        return files

    def _parse_imagerepo(self, imagerepo):
        """Parse imagerepo to extract registry"""
        registry = ""
        registry_url = ""
        index_url = ""
        components = imagerepo.split('/')
        if '.' in components[0] and len(components) >= 2:
            registry = components[0]
            del components[0]
        # if ('.' not in components[0] and
        #         components[0] != "library" and len(components) == 1):
        if ('.' not in components[0] and
                components[0] != "library" and len(components) == 1):
            if ((not registry) or
                    "docker.io" in registry or "docker.com" in registry):
                components.insert(0, "library")
        remoterepo = '/'.join(components)
        if registry:
            try:
                registry_url = Config.conf['docker_registries'][registry][0]
                index_url = Config.conf['docker_registries'][registry][1]
            except (KeyError, NameError, TypeError):
                registry_url = registry
                if "://" not in registry:
                    registry_url = "https://%s" % registry
                index_url = registry_url
            if registry_url:
                self.registry_url = registry_url
            if index_url:
                self.index_url = index_url
        return (imagerepo, remoterepo)

    def _pull_status(self, imagerepo, tag):
        """Print the docker style digest and final pull status lines"""
        if self.pull_quiet:
            if self.pull_digest:
                Msg().out(self.pull_digest)
            return
        if self.pull_digest:
            Msg().out("Digest:", self.pull_digest)
        if self.pull_fetched:
            Msg().out("Status: Downloaded newer image for",
                      imagerepo + ":" + tag)
        else:
            Msg().out("Status: Image is up to date for",
                      imagerepo + ":" + tag)

    def get(self, imagerepo, tag, platform=""):
        """Pull a docker image from a v2 registry or v1 index"""
        Msg().out("Debug: get imagerepo: %s tag: %s" % (imagerepo, tag), l=Msg.DBG)
        (imagerepo, remoterepo) = self._parse_imagerepo(imagerepo)
        self.pull_digest = ""
        self.pull_fetched = False
        self._pull_line("%s: Pulling from %s" % (tag, remoterepo))
        if self.localrepo.cd_imagerepo(imagerepo, tag):
            new_repo = False
        else:
            self.localrepo.setup_imagerepo(imagerepo)
            new_repo = True
        if self.is_v2():
            if not platform:
                platform = HostInfo().platform()
            files = self.get_v2(remoterepo, tag, platform)  # try v2
        else:
            files = self.get_v1(remoterepo, tag)  # try v1
        if new_repo and not files:
            self.localrepo.del_imagerepo(imagerepo, tag, False)
        if files:
            tag_dir = self.localrepo.cd_imagerepo(imagerepo, tag)
            if self.pull_digest and tag_dir:
                FileUtil(tag_dir + "/digest").putdata(self.pull_digest, "w")
            self._pull_status(imagerepo, tag)
        return files

    def get_manifest(self, imagerepo, tag, platform=""):
        """Get image manifest"""
        Msg().out("Debug: get manifest imagerepo: %s tag: %s"
                  % (imagerepo, tag), l=Msg.DBG)
        (dummy, remoterepo) = self._parse_imagerepo(imagerepo)
        if self.is_v2():
            return self.get_v2_image_manifest(remoterepo, tag, platform)
        return ({}, {})

    @staticmethod
    def _header(headers, name):
        """Case insensitive lookup of a response header"""
        if not isinstance(headers, dict):
            return ""
        value = headers.get(name)
        if value is not None:
            return value
        for (key, item) in headers.items():
            if str(key).lower() == name:
                return item
        return ""

    def get_manifest_info(self, imagerepo, tag):
        """Fetch a manifest and the digest the registry reports for it

        A manifest list references the exact bytes stored in the registry,
        so the digest has to come from the registry (Docker-Content-Digest)
        or from the raw response body; hashing the locally re-serialised
        copy would produce a digest nobody else knows.
        Returns (digest, size, media_type, manifest), empty on failure.
        """
        (dummy, remoterepo) = self._parse_imagerepo(imagerepo)
        if not self.is_v2():
            Msg().err("Error: manifest lists need a registry with API v2")
            return (None, 0, "", {})
        url = self.registry_url + "/v2/" + remoterepo + "/manifests/" + tag
        Msg().out("Debug: manifest url", url, l=Msg.DBG)
        reqhdr = [
            'Accept: application/vnd.docker.distribution.manifest.v2+json',
            'Accept: application/vnd.docker.distribution.manifest.list.v2+json',
            'Accept: application/vnd.oci.image.manifest.v1+json',
            'Accept: application/vnd.oci.image.index.v1+json',
        ]
        (hdr, buf) = self._get_url(url, header=reqhdr)
        if self.curl.get_status_code(hdr.data["X-ND-HTTPSTATUS"]) != 200:
            Msg().err("Error: manifest not found or not authorized:",
                      imagerepo + ":" + tag)
            return (None, 0, "", {})
        raw = buf.getvalue()
        try:
            manifest = json.loads(raw.decode())
        except (ValueError, AttributeError, TypeError):
            Msg().err("Error: invalid manifest for:", imagerepo + ":" + tag)
            return (None, 0, "", {})
        digest = str(self._header(hdr.data, "docker-content-digest") or "")
        if not digest:
            digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        media_type = str(self._header(hdr.data, "content-type") or "")
        media_type = media_type.split(";")[0].strip()
        if isinstance(manifest, dict) and manifest.get("mediaType"):
            media_type = manifest["mediaType"]
        return (digest, len(raw), media_type, manifest)

    def get_image_config(self, imagerepo, config_digest):
        """Fetch an image config blob, used for manifest list platforms"""
        (dummy, remoterepo) = self._parse_imagerepo(imagerepo)
        url = (self.registry_url + "/v2/" + remoterepo + "/blobs/" +
               config_digest)
        reqhdr = [
            'Accept: application/vnd.docker.container.image.v1+json',
            'Accept: application/vnd.oci.image.config.v1+json',
        ]
        (hdr, buf) = self._get_url(url, header=reqhdr)
        if self.curl.get_status_code(hdr.data["X-ND-HTTPSTATUS"]) != 200:
            Msg().err("Error: image config not found:", config_digest)
            return {}
        try:
            config = json.loads(buf.getvalue().decode())
        except (ValueError, AttributeError, TypeError):
            return {}
        return config if isinstance(config, dict) else {}

    def push_manifest_list(self, imagerepo, tag, manifest_list):
        """Push a locally stored manifest list to a registry v2"""
        (imagerepo, remoterepo) = self._parse_imagerepo(imagerepo)
        uploader = RegistryUploader(self.registry_url, self.v2_auth_token,
                                    Config.conf['http_insecure'])
        auth = uploader.auth_header(remoterepo)
        if not auth:
            Msg().out("Warning: pushing without registry authentication",
                      l=Msg.WAR)
        media_type = (manifest_list or {}).get("mediaType") or LIST_TYPE
        Msg().out("Info: pushing manifest list:", imagerepo + ":" + tag,
                  l=Msg.INF)
        return uploader.put_manifest(remoterepo, tag, manifest_list, auth,
                                     media_type=media_type)

    def get_tags(self, imagerepo):
        """List tags from a v2 or v1 repositories"""
        Msg().out("Debug: get tags", imagerepo, l=Msg.DBG)
        (dummy, remoterepo) = self._parse_imagerepo(imagerepo)
        if self.is_v2():
            return self.get_v2_image_tags(remoterepo, True)  # try v2
        return self.get_v1_image_tags(remoterepo, True)  # try v1

    def push(self, imagerepo, tag):
        """Push a locally stored image to a docker registry v2.
        Needs no privileges, only network access and optional credentials.
        """
        (imagerepo, remoterepo) = self._parse_imagerepo(imagerepo)
        if not self.localrepo.cd_imagerepo(imagerepo, tag):
            Msg().err("Error: image not found:", imagerepo + ":" + tag)
            return False
        (container_json, layer_files) = self.localrepo.get_image_attributes()
        if not container_json or not layer_files:
            Msg().err("Error: image layers or metadata not found")
            return False

        uploader = RegistryUploader(self.registry_url, self.v2_auth_token,
                                    Config.conf['http_insecure'])
        auth = uploader.auth_header(remoterepo)
        if not auth:
            Msg().out("Warning: pushing without registry authentication",
                      l=Msg.WAR)

        layers = []
        diff_ids = []
        for layer_file in layer_files:
            layer_digest = uploader.file_digest(layer_file)
            diff_ids.append(uploader.diff_id(layer_file))
            layers.append({
                "mediaType": uploader.layer_media_type(layer_file),
                "size": FileUtil(layer_file).size(),
                "digest": layer_digest,
            })
            if uploader.blob_exists(remoterepo, layer_digest, auth):
                Msg().out("Info: layer already present:", layer_digest,
                          l=Msg.INF)
                continue
            Msg().out("Info: pushing layer:", layer_digest, l=Msg.INF)
            if not uploader.upload_blob(remoterepo, layer_digest, auth,
                                        filename=layer_file):
                return False

        container_json = dict(container_json)
        rootfs = dict(container_json.get("rootfs") or {})
        rootfs["type"] = "layers"
        rootfs["diff_ids"] = diff_ids
        container_json["rootfs"] = rootfs
        config_data = json.dumps(container_json).encode("utf-8")
        config_digest = "sha256:" + hashlib.sha256(config_data).hexdigest()
        if not uploader.blob_exists(remoterepo, config_digest, auth):
            Msg().out("Info: pushing image config:", config_digest, l=Msg.INF)
            if not uploader.upload_blob(remoterepo, config_digest, auth,
                                        data=config_data):
                return False

        manifest = {
            "schemaVersion": 2,
            "mediaType": uploader.MANIFEST_TYPE,
            "config": {
                "mediaType": uploader.CONFIG_TYPE,
                "size": len(config_data),
                "digest": config_digest,
            },
            "layers": layers,
        }
        Msg().out("Info: pushing manifest:", imagerepo + ":" + tag, l=Msg.INF)
        return uploader.put_manifest(remoterepo, tag, manifest, auth)

    def search_init(self, pause):
        """Setup new search"""
        self.search_pause = pause
        self.search_page = 0
        self.search_ended = False

    def search_get_page_v1(self, expression, url):
        """Get search results from Docker Hub using v1 API"""
        if expression:
            url = url + "/v1/search?q=%s" % expression
        else:
            url = url + "/v1/search?"
        url += "&page=%s" % str(self.search_page)
        (dummy, buf) = self._get_url(url)
        try:
            repo_list = json.loads(buf.getvalue().decode())
            if repo_list["page"] == repo_list["num_pages"]:
                self.search_ended = True
            return repo_list
        except (IOError, OSError, AttributeError,
                ValueError, TypeError):
            self.search_ended = True
            return []

    def search_get_page_v2(self, expression, url, lines=22, official=None):
        """Search results from Docker Hub using v2 API"""
        if not expression:
            expression = '*'
        if expression and official is None:
            url = url + "/v2/search/repositories?query=%s" % (expression)
        elif expression and official is True:
            url = url + "/v2/search/repositories?query=%s&is_official=%s" % (expression, "true")
        elif expression and official is False:
            url = url + "/v2/search/repositories?query=%s&is_official=%s" % (expression, "false")
        else:
            return []
        url += "&page_size=%d" % (lines)
        if self.search_page != 1:
            url += "&page=%d" % (self.search_page)
        (dummy, buf) = self._get_url(url)
        try:
            repo_list = json.loads(buf.getvalue().decode())
            if repo_list["count"] == self.search_page:
                self.search_ended = True
            return repo_list
        except (IOError, OSError, AttributeError, KeyError,
                ValueError, TypeError):
            self.search_ended = True
            return []

    def search_get_page(self, expression, lines=22):
        """Get search results from Docker Hub"""
        if self.search_ended:
            return []
        self.search_page += 1
        if self.has_search_v2(self.index_url):
            return self.search_get_page_v2(expression, self.index_url, lines)
        if self.has_search_v1():
            return self.search_get_page_v1(expression, self.index_url)
        if self.has_search_v2(self.registry_url):
            return self.search_get_page_v2(expression, self.registry_url, lines)
        if self.has_search_v1(self.registry_url):
            return self.search_get_page_v1(expression, self.registry_url)
        return []


class DockerLocalFileAPI(CommonLocalFileApi):
    """Manipulate Docker container and/or image files"""

    def __init__(self, localrepo):
        CommonLocalFileApi.__init__(self, localrepo)

    def _load_structure(self, tmp_imagedir):
        """Load the structure of a Docker image"""
        structure = {}
        structure["repolayers"] = {}
        structure["repoconfigs"] = {}
        for fname in os.listdir(tmp_imagedir):
            f_path = tmp_imagedir + '/' + fname
            if fname == "repositories":
                structure["repositories"] = \
                        self.localrepo.load_json(f_path)
            elif fname == "manifest.json":
                structure["manifest"] = \
                        self.localrepo.load_json(f_path)
            elif fname.endswith(".json") and FileUtil(f_path).isfile():
                structure["repoconfigs"][fname] = {}
                structure["repoconfigs"][fname]["json"] = self.localrepo.load_json(f_path)
                structure["repoconfigs"][fname]["json_f"] = f_path
            elif FileUtil(f_path).isdir():
                layer_id = fname
                structure["repolayers"][layer_id] = {}
                for layer_f in os.listdir(f_path):
                    layer_f_path = f_path + '/' + layer_f
                    if layer_f == "VERSION":
                        structure["repolayers"][layer_id]["VERSION"] = \
                                self.localrepo.load_json(layer_f_path)
                    elif layer_f == "json":
                        structure["repolayers"][layer_id]["json"] = \
                                self.localrepo.load_json(layer_f_path)
                        structure["repolayers"][layer_id]["json_f"] = layer_f_path
                    elif "layer" in layer_f:
                        structure["repolayers"][layer_id]["layer_f"] = layer_f_path
                    else:
                        Msg().out("Info: warning: unknown file in layer:",
                                  f_path, l=Msg.WAR)
        if not structure["repolayers"]:
            self._load_flat_manifest(structure, tmp_imagedir)
        return structure

    def _load_flat_manifest(self, structure, tmp_imagedir):
        """Fill the structure from the flat manifest of docker 28+

        Newer docker writes every blob as a top level file instead of
        the per layer directories of the older format: the config as
        sha256:<hex>, the layers as <hex>.tar.gz. The layers keep their
        manifest order, which is the chain the repository needs, and a
        digest repeated in one image stays a single blob.
        """
        manifest = structure.get("manifest")
        if not isinstance(manifest, list):
            return
        structure["flat"] = True
        for item in manifest:
            if not isinstance(item, dict):
                continue
            config = str(item.get("Config") or "")
            config_path = os.path.join(tmp_imagedir, config)
            if config and os.path.exists(config_path):
                structure["repoconfigs"][config] = {
                    "json": self.localrepo.load_json(config_path),
                    "json_f": config_path,
                }
            for layer_name in item.get("Layers") or []:
                layer_path = os.path.join(tmp_imagedir, str(layer_name))
                if not os.path.exists(layer_path):
                    continue
                layer_id = os.path.basename(layer_path).split(".", 1)[0]
                if layer_id not in structure["repolayers"]:
                    structure["repolayers"][layer_id] = {
                        "VERSION": "1.0", "layer_f": layer_path,
                    }

    def _find_top_layer_id(self, structure, my_layer_id=""):
        """Find the top layer within a Docker image"""
        if "repolayers" not in structure:
            return ""

        if not my_layer_id:
            # if Python 3 TypeError: 'dict_keys' object is not subscriptable
            if sys.version_info[0] >= 3:
                my_layer_id = list(structure["repolayers"].keys())[0]
            else:
                my_layer_id = structure["repolayers"].keys()[0]

        found = ""
        for layer_id in structure["repolayers"]:
            if "parent" not in structure["repolayers"][layer_id]["json"]:
                continue
            if (my_layer_id ==
                    structure["repolayers"][layer_id]["json"]["parent"]):
                found = self._find_top_layer_id(structure, layer_id)
                break

        if not found:
            return my_layer_id

        return found

    def _sorted_layers(self, structure, top_layer_id):
        """Return the layers sorted"""
        sorted_layers = []
        next_layer = top_layer_id
        while next_layer:
            sorted_layers.append(next_layer)
            if "parent" not in structure["repolayers"][next_layer]["json"]:
                break

            next_layer = structure["repolayers"][next_layer]["json"]["parent"]
            if not next_layer:
                break

        return sorted_layers

    def _get_from_manifest(self, structure, imagetag):
        """Search for image:tag in manifest and return Config and layer ids"""
        if "manifest" in structure:
            for repotag in structure["manifest"]:
                if imagetag in repotag["RepoTags"]:
                    layers = []
                    for layer_file in repotag["Layers"]:
                        # layers.append(layer_file.replace("/layer.tar", ""))
                        layers.append(layer_file)
                    layers.reverse()
                    return (repotag["Config"], layers)
        return ("", [])

    def _load_flat_image(self, structure, imagerepo, tag):
        """Load one image of a flat manifest, layers in manifest order

        Manifest order is base to top and is the only reliable chain
        (a digest can repeat inside one image, so parent links cannot
        express it). The repository ancestry is top to base, as docker
        writes it; repeated digests are kept in the ancestry and the
        blob is stored once.
        """
        imagetag = imagerepo + ':' + tag
        entry = None
        for item in structure.get("manifest") or []:
            if imagetag in (item.get("RepoTags") or []):
                entry = item
                break
        if entry is None:
            Msg().err("Error: image not found in manifest:", imagetag)
            return []
        config = str(entry.get("Config") or "")
        config_json = structure["repoconfigs"].get(config, {}).get("json")
        if not config_json:
            Msg().err("Error: image config not found:", config)
            return []
        self.localrepo.save_json("container.json", config_json)
        layer_ids = []
        added = set()
        for layer_name in entry.get("Layers") or []:
            layer_id = os.path.basename(str(layer_name)).split(".", 1)[0]
            layer_ids.append(layer_id)
            if layer_id in added:
                continue
            layer_file = str(structure["repolayers"][layer_id]["layer_f"])
            if not self._move_layer_to_v1repo(layer_file, layer_id):
                Msg().err("Error: copying layer file", layer_file, l=Msg.VER)
                return []
            added.add(layer_id)
        self.localrepo.save_json("ancestry", list(reversed(layer_ids)))
        return [imagetag]

    def _load_image_step2(self, structure, imagerepo, tag):
        """Load a container image into a repository mimic docker load"""
        if structure.get("flat"):
            return self._load_flat_image(structure, imagerepo, tag)
        imagetag = imagerepo + ':' + tag
        (json_config_file, layers) = self._get_from_manifest(structure, imagetag)
        Msg().out("Debug: json config file ->", json_config_file, l=Msg.DBG)
        if json_config_file:
            layer_id = json_config_file.replace(".json", "")
            Msg().out("Debug: layer_id ->", layer_id, l=Msg.DBG)
            Msg().out("Debug: structure ->", structure, l=Msg.DBG)
            json_file = structure["repoconfigs"][json_config_file]["json_f"]
            self._move_layer_to_v1repo(json_file, layer_id, "container.json")
        top_layer_id = self._find_top_layer_id(structure)
        layers = self._sorted_layers(structure, top_layer_id)
        for layer_id in layers:
            Msg().out("Info: adding layer:", layer_id, l=Msg.INF)
            if str(structure["repolayers"][layer_id]["VERSION"]) != "1.0":
                Msg().err("Error: layer version unknown")
                return []
            for layer_item in ("json_f", "layer_f"):
                filename = str(structure["repolayers"][layer_id][layer_item])
                if not self._move_layer_to_v1repo(filename, layer_id):
                    Msg().err("Error: copying %s file %s" % (layer_item[:-2], filename), l=Msg.VER)
                    return []
        self.localrepo.save_json("ancestry", layers)
        if self._imagerepo:
            imagetag = self._imagerepo + ':' + tag
        return [imagetag]

    def _load_repositories(self, structure):
        """Load other image repositories into this local repo"""
        if "repositories" not in structure:
            return False
        loaded_repositories = []
        for imagerepo in structure["repositories"]:
            for tag in structure["repositories"][imagerepo]:
                if imagerepo and tag:
                    loaded_repo = self._load_image(structure, imagerepo, tag)
                    if loaded_repo:
                        loaded_repositories.extend(loaded_repo)
        return loaded_repositories

    @staticmethod
    def _split_repotag(name):
        """Split a manifest RepoTags entry into (repository, tag)"""
        text = str(name).strip()
        if "@" in text:
            text = text.split("@", 1)[0]
        if ":" in text.rsplit("/", 1)[-1]:
            return tuple(text.rsplit(":", 1))
        return (text, "latest")

    def load(self, tmp_imagedir, imagerepo=None, tag=None):
        """Load a Docker file created with docker save, mimic Docker
        load. The file is a tarball containing several layers, each
        layer has metadata and data content (directory tree) stored
        as a tar file.
        """
        self._imagerepo = imagerepo
        structure = self._load_structure(tmp_imagedir)
        if not structure:
            Msg().err("Error: failed to load image structure")
            return []
        if "repositories" in structure and structure["repositories"]:
            repositories = self._load_repositories(structure)
        elif isinstance(structure.get("manifest"), list) and not imagerepo:
            repositories = []
            for repotag in structure["manifest"]:
                for name in repotag.get("RepoTags") or []:
                    (repo, tag) = self._split_repotag(name)
                    repositories.extend(self._load_image(structure, repo, tag))
        else:
            if not imagerepo:
                imagerepo = Unique().imagename()
            tag = tag or Unique().imagetag()
            repositories = self._load_image(structure, imagerepo, tag)
        return repositories

    def _save_image(self, imagerepo, tag, structure, tmp_imagedir):
        """Prepare structure with metadata for the image"""
        self.localrepo.cd_imagerepo(imagerepo, tag)
        (container_json, layer_files) = self.localrepo.get_image_attributes()
        json_file = tmp_imagedir + "/container.json"
        if (not container_json) or \
           (not self.localrepo.save_json(json_file, container_json)):
            return False
        config_layer_file = str(ChkSUM().sha256(json_file)) + ".json"
        FileUtil(json_file).rename(tmp_imagedir + '/' + config_layer_file)
        manifest_item = {}
        manifest_item["Config"] = config_layer_file
        manifest_item["RepoTags"] = [imagerepo + ':' + tag, ]
        manifest_item["Layers"] = []
        if imagerepo not in structure["repositories"]:
            structure["repositories"][imagerepo] = {}
        parent_layer_id = ""
        for layer_f in layer_files:
            try:
                layer_id = re.search(r"^(?:[^:]+:)?([a-z0-9]+)(?:\.layer)?$",
                                     os.path.basename(layer_f)).group(1)
            except AttributeError:
                return False
            if os.path.exists(tmp_imagedir + "/" + layer_id):
                continue
            FileUtil(tmp_imagedir + "/" + layer_id).mkdir()
            if not FileUtil(layer_f).copyto(tmp_imagedir + "/"
                                            + layer_id + "/layer.tar"):
                return False
            manifest_item["Layers"].append(layer_id + "/layer.tar")
            json_string = self.create_container_meta(layer_id)
            if parent_layer_id:
                json_string["parent"] = parent_layer_id
            else:
                structure["repositories"][imagerepo][tag] = layer_id
            parent_layer_id = layer_id
            if not self.localrepo.save_json(tmp_imagedir + "/"
                                            + layer_id + "/json", json_string):
                return False
            if not FileUtil(tmp_imagedir + "/" +
                            layer_id + "/VERSION").putdata("1.0", 'w'):
                return False
        structure["manifest"].append(manifest_item)
        return True

    def save(self, imagetag_list, imagefile):
        """Save a set of image tags to a file similarly to docker save
        """
        tmp_imagedir = FileUtil("save").mktmp()
        try:
            os.makedirs(tmp_imagedir)
        except (IOError, OSError):
            return False
        structure = {}
        structure["manifest"] = []
        structure["repositories"] = {}
        status = False
        for (imagerepo, tag) in imagetag_list:
            status = self._save_image(imagerepo, tag, structure, tmp_imagedir)
            if not status:
                Msg().err("Error: save image failed:", imagerepo + ':' + tag)
                break
        if status:
            self.localrepo.save_json(tmp_imagedir + "/manifest.json",
                                     structure["manifest"])
            self.localrepo.save_json(tmp_imagedir + "/repositories",
                                     structure["repositories"])
            if not FileUtil(tmp_imagedir).tar(imagefile):
                Msg().err("Error: save image failed in writing tar", imagefile)
                status = False
        else:
            Msg().err("Error: no images specified")
        FileUtil(tmp_imagedir).remove(recursive=True)
        return status

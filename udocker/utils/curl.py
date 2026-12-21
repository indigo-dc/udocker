# -*- coding: utf-8 -*-
"""Classes for HTTP downloads and tools"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

from udocker.genstr import is_genstr
from udocker.config import Config
from udocker.msg import Msg
from udocker.utils.fileutil import FileUtil
from udocker.utils.uprocess import Uprocess

if sys.version_info[0] >= 3:
    from io import BytesIO as strio
else:
    from StringIO import StringIO as strio


class CurlHeader(object):
    """An http header parser for the HTTP backends
    Allows to retrieve the header fields and the status.
    Allows to obtain just the header by stopping the
    download (returning -1) e.g to get the content length
    this is useful if the RESTful interface or web server
    does not implement HEAD.
    """

    def __init__(self):
        self.sizeonly = False
        self.data = {}
        self.data["X-ND-HTTPSTATUS"] = ""
        self.data["X-ND-CURLSTATUS"] = ""

    def write(self, buff):
        """Write is called by Curl()"""
        if not isinstance(buff, str):
            buff = buff.decode()
        pair = buff.split(":", 1)
        if len(pair) == 2:
            key = pair[0].strip().lower()
            if key:
                self.data[key] = pair[1].strip()
        elif pair[0].startswith("HTTP/"):
            self.data["X-ND-HTTPSTATUS"] = buff.strip()
        elif (self.sizeonly and
              pair[0].strip() == "" and
              "location" not in self.data):
            return -1
        return None

    def setvalue_from_file(self, in_filename):
        """Load header content from file instead of from Curl()
        Alternative to write() to be used with the curl executable
        version.
        """
        try:
            infile = open(in_filename, 'r')
        except (IOError, OSError):
            return False
        for line in infile:
            self.write(line)
        infile.close()
        return True

    def getvalue(self):
        """Return the curl data buffer"""
        return str(self.data)

    def __str__(self):
        """Return a string representation"""
        return str(self.data)


class GetURL(object):
    """File downloader using urllib or a curl cli executable"""

    def __init__(self):
        """Load configuration common to the implementations"""
        self.timeout = Config.conf['timeout']
        self.ctimeout = Config.conf['ctimeout']
        self.download_timeout = Config.conf['download_timeout']
        self.agent = Config.conf['http_agent']
        self.http_proxy = Config.conf['http_proxy']
        self.cache_support = False
        self.insecure = Config.conf['http_insecure']
        self._curl_exec = Config.conf['use_curl_executable']
        self._select_implementation()

    # pylint: disable=protected-access
    def _select_implementation(self):
        """Select which implementation to use"""
        proxy = self.http_proxy
        if not proxy and not self._curl_exec:
            try:
                for value in urllib.request.getproxies().values():
                    if GetURLurllib.is_socks(value):
                        proxy = value
                        break
            except (OSError, ValueError):
                pass
        if self._curl_exec:
            if GetURLexeCurl().is_available():
                self._geturl = GetURLexeCurl()
                self.cache_support = True
                Msg().out("Debug: using curl executable",
                          self._geturl._curl_exec, l=Msg.DBG)
            else:
                Msg().err("Error: UDOCKER_USE_CURL_EXECUTABLE is set but "
                          "the curl executable was not found")
                raise NameError('curl executable not available')
        elif GetURLurllib.is_socks(proxy):
            if GetURLexeCurl().is_available():
                self._geturl = GetURLexeCurl()
                self.cache_support = True
                Msg().out("Debug: using curl executable for SOCKS proxy",
                          self._geturl._curl_exec, l=Msg.DBG)
            else:
                Msg().err("Error: a SOCKS proxy needs the curl executable")
                raise NameError('curl executable needed for SOCKS proxy')
        elif GetURLurllib().is_available():
            self._geturl = GetURLurllib()
            self.cache_support = True
            Msg().out("Debug: using urllib", l=Msg.DBG)
        elif GetURLexeCurl().is_available():
            self._geturl = GetURLexeCurl()
            self.cache_support = True
            Msg().out("Debug: using curl executable", self._geturl._curl_exec, l=Msg.DBG)
        else:
            Msg().err("Error: need urllib or curl to perform downloads")
            raise NameError('need urllib or curl')

    def get_content_length(self, hdr):
        """Get content length from the http header"""
        try:
            return int(hdr.data["content-length"])
        except (ValueError, TypeError):
            return -1

    def set_insecure(self, bool_value=True):
        """Use insecure downloads no SSL verification"""
        self.insecure = bool_value
        self._geturl.insecure = bool_value

    def set_proxy(self, http_proxy):
        """Specify a socks http proxy"""
        self.http_proxy = http_proxy
        self._geturl.http_proxy = http_proxy

    def get(self, *args, **kwargs):
        """Get URL using selected implementation
        Example:
            get(url, ctimeout=5, timeout=5, header=[]):
        """
        if len(args) != 1:
            raise TypeError('wrong number of arguments')
        return self._geturl.get(*args, **kwargs)

    def post(self, *args, **kwargs):
        """POST using selected implementation"""
        if len(args) != 2:
            raise TypeError('wrong number of arguments')
        kwargs["post"] = args[1]
        return self._geturl.get(args[0], **kwargs)

    def get_status_code(self, status_line):
        """
        Get http status code from http status line.
        Status-Line = HTTP-Version Status-Code Reason-Phrase CRLF
        """
        try:
            return int(status_line.split(' ')[1])
        except ValueError:
            return 400
        except IndexError:
            return 404


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Return redirect responses to the caller instead of following them"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Never follow a redirect inside urllib"""
        return None


class GetURLurllib(GetURL):
    """Downloader implementation using the Python standard library"""

    _REDIRECT_CODES = (301, 302, 303, 307, 308)
    _MAX_REDIRECTS = 50

    def __init__(self):
        GetURL.__init__(self)
        self._url = None

    def is_available(self):
        """The standard library is always available"""
        return True

    def _select_implementation(self):
        """Override the parent class method"""
        return

    @staticmethod
    def is_socks(proxy):
        """Check whether the proxy uses the SOCKS protocol"""
        if not proxy or "://" not in str(proxy):
            return False
        return str(proxy).split("://", 1)[0].lower().startswith("socks")

    def _ssl_context(self):
        """TLS context honoring --insecure and the host CA bundle"""
        context = ssl.create_default_context()
        if self.insecure:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            return context
        if not context.get_ca_certs():
            for path in ("/etc/ssl/certs/ca-certificates.crt",
                         "/etc/pki/tls/certs/ca-bundle.crt",
                         "/etc/ssl/ca-bundle.pem", "/etc/ssl/cert.pem"):
                if not os.path.isfile(path):
                    continue
                try:
                    context.load_verify_locations(cafile=path)
                except (OSError, ssl.SSLError):
                    continue
                break
        return context

    def _opener(self, kwargs):
        """Build an opener with the proxy and TLS settings of this call"""
        handlers = [_NoRedirectHandler()]
        proxy = kwargs.get("proxy") or self.http_proxy
        if proxy:
            proxies = {"http": str(proxy), "https": str(proxy)}
            handlers.append(urllib.request.ProxyHandler(proxies))
        else:
            handlers.append(urllib.request.ProxyHandler())
        handlers.append(urllib.request.HTTPSHandler(
            context=self._ssl_context()))
        return urllib.request.build_opener(*handlers)

    @staticmethod
    def _headers(url, kwargs):
        """Request header lines as (name, value) tuples"""
        headers = []
        for item in kwargs.get("header", []) or []:
            item = str(item)
            if item.startswith("Authorization: Bearer"):
                if "Signature=" in url or "redirect" in kwargs:
                    continue
            headers.append(item)
        if "post" in kwargs and not any(
                item.lower().startswith("content-type:") for item in headers):
            headers.append("Content-Type: application/json")
        return headers

    @staticmethod
    def _drop_authorization(headers):
        """Remove credentials before following a cross-host redirect"""
        return [item for item in headers
                if not item.lower().startswith("authorization:")]

    @staticmethod
    def _request(url, method, body, headers, agent):
        """Build a urllib Request, merging repeated header names"""
        request = urllib.request.Request(url, data=body, method=method)
        collected = []
        index = {}
        for item in headers:
            fields = item.split(":", 1)
            if len(fields) != 2:
                continue
            name = fields[0].strip()
            value = fields[1].strip()
            if not name:
                continue
            key = name.lower()
            if key in index:
                pos = index[key]
                collected[pos] = (collected[pos][0],
                                  collected[pos][1] + ", " + value)
            else:
                index[key] = len(collected)
                collected.append((name, value))
        for (name, value) in collected:
            request.add_header(name, value)
        if agent:
            request.add_header("User-Agent", agent)
        return request

    @staticmethod
    def _status_line(resp, code):
        """HTTP status line in the format libcurl writes to headers"""
        version = getattr(resp, "version", None)
        if version is None:
            version = getattr(getattr(resp, "fp", None), "version", None)
        prefix = {10: "HTTP/1.0", 11: "HTTP/1.1",
                  20: "HTTP/2"}.get(version, "HTTP/1.1")
        reason = getattr(resp, "reason", None)
        if reason is None:
            reason = getattr(resp, "msg", "") or ""
        return "%s %d %s" % (prefix, code, reason)

    def _write_headers(self, hdr, resp, code):
        """Populate the CurlHeader from an urllib response"""
        hdr.data["X-ND-HTTPSTATUS"] = self._status_line(resp, code)
        for (key, value) in resp.headers.items():
            hdr.write("%s: %s\r\n" % (key, value))
        hdr.data["X-ND-CURLSTATUS"] = 0

    def get(self, *args, **kwargs):
        """http get implementation using the standard library"""
        hdr = CurlHeader()
        buf = strio()
        if len(args) != 1:
            raise TypeError('wrong number of arguments')
        url = str(args[0])
        self._url = url
        hdr.data["X-ND-CURLSTATUS"] = 0
        if "header" in kwargs:
            hdr.data["X-ND-HEADERS"] = kwargs["header"]
        method = "GET"
        body = None
        if kwargs.get("nobody"):
            method = "HEAD"
        elif "post" in kwargs:
            method = "POST"
            body = json.dumps(kwargs["post"]).encode("utf-8")
        headers = self._headers(url, kwargs)
        ofile = kwargs.get("ofile")
        offset = 0
        if ofile and kwargs.get("resume") and os.path.exists(ofile):
            try:
                offset = os.path.getsize(ofile)
            except OSError:
                offset = 0
        if ofile and offset:
            headers.append("Range: bytes=%d-" % offset)
        if ofile:
            timeout = self.download_timeout
        else:
            timeout = kwargs.get("timeout", self.timeout)
        max_redirects = self._MAX_REDIRECTS if kwargs.get("follow") else 0
        redirects = 0
        retried_range = False
        while True:
            request = self._request(url, method, body, headers, self.agent)
            Msg().out("Debug: urllib url", url, l=Msg.DBG)
            Msg().out("Debug: urllib arg ", kwargs, l=Msg.DBG)
            try:
                resp = self._opener(kwargs).open(request,
                                                 timeout=timeout)
            except urllib.error.HTTPError as error:
                resp = error
            except (urllib.error.URLError, OSError, ValueError) as error:
                reason = getattr(error, "reason", error)
                hdr.data["X-ND-CURLSTATUS"] = \
                    getattr(reason, "errno", None) or 1
                Msg().out("Debug: urllib error", str(error), l=Msg.DBG)
                return (hdr, buf)
            try:
                status = int(getattr(resp, "code", None) or
                             getattr(resp, "status", 0) or 0)
                self._write_headers(hdr, resp, status)
                if (redirects < max_redirects and
                        status in self._REDIRECT_CODES and
                        resp.headers.get("location")):
                    location = resp.headers.get("location")
                    newurl = urllib.parse.urljoin(url, location)
                    if (urllib.parse.urlsplit(newurl).netloc !=
                            urllib.parse.urlsplit(url).netloc):
                        headers = self._drop_authorization(headers)
                    if (status == 303 or
                            (status in (301, 302) and method == "POST")):
                        method = "GET"
                        body = None
                        headers = [item for item in headers
                                   if not item.lower().startswith(
                                       "content-type:")]
                    url = newurl
                    redirects += 1
                    continue
                if ofile:
                    if status == 416 and offset and not retried_range:
                        retried_range = True
                        offset = 0
                        headers = [item for item in headers
                                   if not item.lower().startswith("range:")]
                        continue
                    if status in (200, 206):
                        mode = "ab" if (status == 206 and offset) else "wb"
                        try:
                            filep = open(ofile, mode)
                        except (IOError, OSError):
                            Msg().err("Error: opening download file: %s" %
                                      ofile)
                            raise
                        with filep:
                            while True:
                                chunk = resp.read(65536)
                                if not chunk:
                                    break
                                filep.write(chunk)
                    elif status == 401 or 300 <= status <= 308:
                        pass    # caller follows redirect or authenticates
                    else:
                        Msg().err("Error: in download: " + str(
                            hdr.data["X-ND-HTTPSTATUS"]))
                        return (hdr, buf)
                elif kwargs.get("nobody") or kwargs.get("sizeonly"):
                    pass
                else:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        buf.write(chunk)
                return (hdr, buf)
            except (OSError, ValueError) as error:
                hdr.data["X-ND-CURLSTATUS"] = \
                    getattr(error, "errno", None) or 1
                Msg().out("Debug: urllib error", str(error), l=Msg.DBG)
                return (hdr, buf)
            finally:
                try:
                    resp.close()
                except (AttributeError, OSError):
                    pass


class GetURLexeCurl(GetURL):
    """Downloader implementation using curl cli executable"""

    def __init__(self):
        GetURL.__init__(self)
        self._opts = None
        self._files = None

    def is_available(self):
        """Can we use this approach for download"""
        return bool(FileUtil("curl").find_exec())

    def _select_implementation(self):
        """Override the parent class method"""
        return

    def _set_defaults(self):
        """Set defaults for curl command line options"""
        self._opts = {
            "insecure": [],
            "header": [],
            "verbose": [],
            "nobody": [],
            "proxy": [],
            "resume": [],
            "ctimeout": ["--connect-timeout", str(self.ctimeout)],
            "timeout": ["-m", str(self.timeout)],
            "other": ["-s", "-q", "-S"]
        }
        if self.insecure:
            self._opts["insecure"] = ["-k"]
        if Msg().level > Msg.DBG:
            self._opts["verbose"] = ["-v"]
        self._files = {
            "url":  "",
            "error_file": FileUtil("execurl_err").mktmp(),
            "output_file": FileUtil("execurl_out").mktmp(),
            "header_file": FileUtil("execurl_hdr").mktmp()
        }

    def _mkcurlcmd(self, *args, **kwargs):
        """Prepare curl command line according to invocation options"""
        self._files["url"] = str(args[0])
        if "follow" in kwargs and kwargs["follow"]:
            self._opts["follow"] = ["-L"]
        if "post" in kwargs:
            self._opts["post"] = ["-X", "POST", "-H",
                                  "Content-Type: application/json"]
            self._opts["post"] += ["-d", json.dumps(kwargs["post"])]
        if "ctimeout" in kwargs:
            self._opts["ctimeout"] = ["--connect-timeout",
                                      str(kwargs["ctimeout"])]
        if "timeout" in kwargs:
            self._opts["timeout"] = ["-m", str(kwargs["timeout"])]
        if "proxy" in kwargs and kwargs["proxy"]:
            self._opts["proxy"] = ["--proxy", str(kwargs["proxy"])]
        elif self.http_proxy:
            self._opts["proxy"] = ["--proxy", self.http_proxy]
        if "header" in kwargs:
            for header_item in kwargs["header"]:
                if str(header_item).startswith("Authorization: Bearer"):
                    if "Signature=" in self._files["url"]:
                        continue
                    if "redirect" in kwargs:
                        continue
                self._opts["header"] += ["-H", str(header_item)]
        if 'v' in kwargs and kwargs['v']:
            self._opts["verbose"] = ["-v"]
        if (kwargs.get("nobody") or kwargs.get("sizeonly")):
            self._opts["nobody"] = ["--head"]
        if "ofile" in kwargs:
            FileUtil(self._files["output_file"]).remove()
            self._files["output_file"] = kwargs["ofile"] + ".tmp"
            self._opts["timeout"] = ["-m", str(self.download_timeout)]
            if "resume" in kwargs and kwargs["resume"]:
                self._opts["resume"] = ["-C", "-"]
        cmd = ["curl"]
        if self._curl_exec and is_genstr(self._curl_exec):
            cmd = [self._curl_exec]
        for opt in self._opts.values():
            cmd += opt
        cmd.extend(["-D", self._files["header_file"], "-o",
                    self._files["output_file"], "--stderr",
                    self._files["error_file"], self._files["url"]])
        return cmd

    def get(self, *args, **kwargs):
        """http get implementation using the curl cli executable"""
        hdr = CurlHeader()
        buf = strio()
        self._set_defaults()
        cmd = self._mkcurlcmd(*args, **kwargs)
        status = Uprocess().call(cmd, close_fds=True, stderr=Msg.chlderr,
                                 stdout=Msg.chlderr)  # call curl
        hdr.setvalue_from_file(self._files["header_file"])
        hdr.data["X-ND-CURLSTATUS"] = status
        if status:
            err_down = str(FileUtil(self._files["error_file"]).getdata('r'))
            Msg().err("Error: in download: %s", err_down)
            FileUtil(self._files["output_file"]).remove()
            return (hdr, buf)
        status_code = self.get_status_code(hdr.data["X-ND-HTTPSTATUS"])
        if "header" in kwargs:
            hdr.data["X-ND-HEADERS"] = kwargs["header"]
        if status_code == 401:  # needs authentication
            pass
        elif 300 <= status_code <= 308:  # redirect
            pass
        elif "ofile" in kwargs:
            if status_code == 206 and "resume" in kwargs:
                os.rename(self._files["output_file"], kwargs["ofile"])
            elif status_code == 416:
                if "resume" in kwargs:
                    kwargs["resume"] = False
                (hdr, buf) = self.get(self._files["url"], **kwargs)
            elif status_code != 200:
                Msg().err("Error: in download: ", str(
                    hdr.data["X-ND-HTTPSTATUS"]), ": ", str(status))
                FileUtil(self._files["output_file"]).remove()
            else:  # OK downloaded
                os.rename(self._files["output_file"], kwargs["ofile"])
        if "ofile" not in kwargs:
            try:
                buf = strio(open(self._files["output_file"], 'rb').read())
            except (IOError, OSError):
                Msg().err("Error: reading curl output file to buffer")
            FileUtil(self._files["output_file"]).remove()
        FileUtil(self._files["error_file"]).remove()
        FileUtil(self._files["header_file"]).remove()
        return (hdr, buf)

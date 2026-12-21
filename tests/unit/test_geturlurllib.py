#!/usr/bin/env python

# -*- coding: utf-8 -*-
"""
udocker unit tests: GetURLurllib

HTTP behaviour checked against a local server: responses, errors,
redirects, HEAD and size-only requests, POST, file downloads, resume
with Range/416, header filtering and repeated headers.
"""

import json
import os
import socket
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker.config import Config
from udocker.utils.curl import GetURL
from udocker.utils.curl import GetURLurllib
import collections

collections.Callable = collections.abc.Callable

BLOB = b"x" * 200000
RANGE_DATA = b"abcdefghij" * 1000
PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
             "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


class _Handler(BaseHTTPRequestHandler):
    """Test HTTP server for the urllib backend."""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        """Keep test output clean"""
        pass

    def _send(self, code, body=b"", headers=None, head=False):
        """Write a response with Content-Length"""
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        for (name, value) in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_HEAD(self):
        """HEAD requests"""
        self.server.methods.append("HEAD")
        if self.path.startswith("/missing"):
            self._send(404, b"", head=True)
        else:
            self._send(200, b"hello world", head=True)

    def do_GET(self):
        """GET requests"""
        self.server.methods.append("GET")
        self.server.headers_seen.append(dict(self.headers.items()))
        if self.path.startswith("/hello"):
            self._send(200, b"hello world",
                       {"X-Test": "yes", "Content-Type": "text/plain"})
        elif self.path.startswith("/missing"):
            self._send(404, b"missing")
        elif self.path.startswith("/redir"):
            self._send(302, b"", {"Location": "/hello"})
        elif self.path.startswith("/echo-auth"):
            auth = self.headers.get("Authorization") or "none"
            self._send(200, auth.encode())
        elif self.path.startswith("/blob"):
            self._send(200, BLOB)
        elif self.path.startswith("/range"):
            self._serve_range()
        else:
            self._send(200, b"ok")

    def _serve_range(self):
        """Serve RANGE_DATA honoring a single Range: bytes=N- header"""
        value = self.headers.get("Range")
        if value and value.startswith("bytes="):
            start = int(value[len("bytes="):].split("-", 1)[0])
            if start >= len(RANGE_DATA):
                self._send(416, b"", {
                    "Content-Range": "bytes */%d" % len(RANGE_DATA)})
                return
            body = RANGE_DATA[start:]
            self._send(206, body, {
                "Content-Range": "bytes %d-%d/%d" % (
                    start, len(RANGE_DATA) - 1, len(RANGE_DATA))})
            return
        self._send(200, RANGE_DATA)

    def do_POST(self):
        """POST requests"""
        self.server.methods.append("POST")
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.post_body.append(body)
        self.server.headers_seen.append(dict(self.headers.items()))
        payload = json.dumps({
            "method": "POST",
            "body": body.decode(),
            "content_type": self.headers.get("Content-Type"),
        }).encode()
        self._send(201, payload)


class GetURLurllibTestCase(TestCase):
    """Test GetURLurllib against a local HTTP server."""

    @classmethod
    def setUpClass(cls):
        cls.saved_env = {}
        for name in PROXY_ENV:
            if name in os.environ:
                cls.saved_env[name] = os.environ.pop(name)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.methods = []
        cls.server.headers_seen = []
        cls.server.post_body = []
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        os.environ.update(cls.saved_env)

    def setUp(self):
        Config().getconf()
        Config().conf['timeout'] = 2
        Config().conf['ctimeout'] = 2
        Config().conf['download_timeout'] = 2
        Config().conf['http_agent'] = ""
        Config().conf['http_proxy'] = ""
        Config().conf['http_insecure'] = False
        Config().conf['use_curl_executable'] = ""
        self.server.methods = []
        self.server.headers_seen = []
        self.server.post_body = []
        self.geturl = GetURL()

    def tearDown(self):
        pass

    def test_01_get_ok(self):
        """Test01 GET returns the body, headers and status"""
        (hdr, buf) = self.geturl.get(self.base + "/hello")
        self.assertEqual(buf.getvalue(), b"hello world")
        self.assertEqual(hdr.data["X-ND-HTTPSTATUS"], "HTTP/1.1 200 OK")
        self.assertEqual(hdr.data["content-length"], "11")
        self.assertEqual(hdr.data["content-type"], "text/plain")
        self.assertEqual(hdr.data["x-test"], "yes")
        self.assertEqual(hdr.data["X-ND-CURLSTATUS"], 0)
        self.assertEqual(self.geturl.get_status_code(
            hdr.data["X-ND-HTTPSTATUS"]), 200)

    def test_02_get_not_found(self):
        """Test02 an HTTP error returns its headers and body"""
        (hdr, buf) = self.geturl.get(self.base + "/missing")
        self.assertEqual(self.geturl.get_status_code(
            hdr.data["X-ND-HTTPSTATUS"]), 404)
        self.assertEqual(buf.getvalue(), b"missing")
        self.assertEqual(hdr.data["X-ND-CURLSTATUS"], 0)

    def test_03_redirect_not_followed(self):
        """Test03 a redirect is returned when follow is not requested"""
        (hdr, buf) = self.geturl.get(self.base + "/redir")
        self.assertEqual(self.geturl.get_status_code(
            hdr.data["X-ND-HTTPSTATUS"]), 302)
        self.assertEqual(hdr.data["location"], "/hello")
        self.assertEqual(buf.getvalue(), b"")

    def test_04_redirect_followed(self):
        """Test04 follow=True follows a relative redirect"""
        (hdr, buf) = self.geturl.get(self.base + "/redir", follow=True)
        self.assertEqual(self.geturl.get_status_code(
            hdr.data["X-ND-HTTPSTATUS"]), 200)
        self.assertEqual(buf.getvalue(), b"hello world")
        self.assertEqual(self.server.methods, ["GET", "GET"])

    def test_05_nobody(self):
        """Test05 nobody=1 sends HEAD and returns no body"""
        (hdr, buf) = self.geturl.get(self.base + "/hello", nobody=1)
        self.assertEqual(self.geturl.get_status_code(
            hdr.data["X-ND-HTTPSTATUS"]), 200)
        self.assertEqual(hdr.data["content-length"], "11")
        self.assertEqual(buf.getvalue(), b"")
        self.assertEqual(self.server.methods, ["HEAD"])

    def test_06_sizeonly(self):
        """Test06 sizeonly reads the headers and drops the body"""
        (hdr, buf) = self.geturl.get(self.base + "/blob", sizeonly=True)
        self.assertEqual(self.geturl.get_status_code(
            hdr.data["X-ND-HTTPSTATUS"]), 200)
        self.assertEqual(hdr.data["content-length"], str(len(BLOB)))
        self.assertEqual(buf.getvalue(), b"")
        self.assertEqual(self.geturl.get_content_length(hdr), len(BLOB))

    def test_07_post(self):
        """Test07 post() sends JSON with the JSON content type"""
        (hdr, buf) = self.geturl.post(self.base + "/post", {"a": 1})
        self.assertEqual(self.geturl.get_status_code(
            hdr.data["X-ND-HTTPSTATUS"]), 201)
        echoed = json.loads(buf.getvalue().decode())
        self.assertEqual(echoed["method"], "POST")
        self.assertEqual(json.loads(echoed["body"]), {"a": 1})
        self.assertEqual(echoed["content_type"], "application/json")
        self.assertEqual(self.server.methods, ["POST"])

    def test_08_ofile_download(self):
        """Test08 ofile streams the body to the file"""
        handle = tempfile.NamedTemporaryFile(delete=False)
        handle.close()
        try:
            (hdr, buf) = self.geturl.get(self.base + "/range",
                                         ofile=handle.name)
            self.assertEqual(self.geturl.get_status_code(
                hdr.data["X-ND-HTTPSTATUS"]), 200)
            self.assertEqual(buf.getvalue(), b"")
            with open(handle.name, "rb") as filep:
                self.assertEqual(filep.read(), RANGE_DATA)
        finally:
            os.remove(handle.name)

    def test_09_ofile_resume(self):
        """Test09 resume sends Range and appends a 206 response"""
        handle = tempfile.NamedTemporaryFile(delete=False)
        handle.write(RANGE_DATA[:100])
        handle.close()
        try:
            (hdr, buf) = self.geturl.get(self.base + "/range",
                                         ofile=handle.name, resume=True)
            self.assertEqual(self.geturl.get_status_code(
                hdr.data["X-ND-HTTPSTATUS"]), 206)
            self.assertEqual(buf.getvalue(), b"")
            with open(handle.name, "rb") as filep:
                self.assertEqual(filep.read(), RANGE_DATA)
            ranges = [h.get("Range") for h in self.server.headers_seen]
            self.assertIn("bytes=100-", ranges)
        finally:
            os.remove(handle.name)

    def test_10_ofile_resume_416(self):
        """Test10 a 416 on resume retries without Range and overwrites"""
        handle = tempfile.NamedTemporaryFile(delete=False)
        handle.write(RANGE_DATA + b"extra")
        handle.close()
        try:
            (hdr, buf) = self.geturl.get(self.base + "/range",
                                         ofile=handle.name, resume=True)
            self.assertEqual(self.geturl.get_status_code(
                hdr.data["X-ND-HTTPSTATUS"]), 200)
            self.assertEqual(buf.getvalue(), b"")
            with open(handle.name, "rb") as filep:
                self.assertEqual(filep.read(), RANGE_DATA)
            ranges = [h.get("Range") for h in self.server.headers_seen]
            self.assertIn("bytes=%d-" % len(RANGE_DATA + b"extra"), ranges)
            self.assertIn(None, ranges)
        finally:
            os.remove(handle.name)

    def test_11_header_filter(self):
        """Test11 Bearer auth is dropped for signature and redirect URLs"""
        (hdr, buf) = self.geturl.get(
            self.base + "/echo-auth",
            header=["Authorization: Bearer secret", "X-Other: 1"])
        self.assertEqual(buf.getvalue(), b"Bearer secret")
        self.assertEqual(hdr.data["X-ND-HEADERS"],
                         ["Authorization: Bearer secret", "X-Other: 1"])

        (hdr, buf) = self.geturl.get(
            self.base + "/echo-auth?Signature=abc",
            header=["Authorization: Bearer secret"])
        self.assertEqual(buf.getvalue(), b"none")

        (hdr, buf) = self.geturl.get(
            self.base + "/echo-auth",
            header=["Authorization: Bearer secret"], redirect=True)
        self.assertEqual(buf.getvalue(), b"none")

    def test_12_repeated_headers(self):
        """Test12 repeated Accept headers are merged into one line"""
        (hdr, buf) = self.geturl.get(
            self.base + "/hello",
            header=["Accept: application/json",
                    "Accept: application/octet-stream"])
        self.assertEqual(buf.getvalue(), b"hello world")
        seen = self.server.headers_seen[-1]
        self.assertEqual(seen.get("Accept"),
                         "application/json, application/octet-stream")

    def test_13_network_error(self):
        """Test13 connection failures return an error header, not raise"""
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        (hdr, buf) = self.geturl.get("http://127.0.0.1:%d/" % port,
                                     timeout=1)
        self.assertNotEqual(hdr.data["X-ND-CURLSTATUS"], 0)
        self.assertEqual(buf.getvalue(), b"")

    def test_14_socks_detection(self):
        """Test14 GetURLurllib.is_socks() recognizes SOCKS schemes"""
        self.assertTrue(GetURLurllib.is_socks("socks5://host:1080"))
        self.assertTrue(GetURLurllib.is_socks("socks5h://host:1080"))
        self.assertTrue(GetURLurllib.is_socks("socks4://host:1080"))
        self.assertFalse(GetURLurllib.is_socks("http://host:3128"))
        self.assertFalse(GetURLurllib.is_socks(""))
        self.assertFalse(GetURLurllib.is_socks(None))

    @patch('udocker.utils.curl.os.path.isfile')
    @patch('udocker.utils.curl.ssl.create_default_context')
    def test_15_ssl_ca_fallback(self, mock_ctx, mock_isfile):
        """Test15 a frozen Python without its CA path loads a host bundle"""
        context = Mock()
        context.get_ca_certs.return_value = []
        mock_ctx.return_value = context
        mock_isfile.side_effect = (
            lambda path: path == "/etc/ssl/certs/ca-certificates.crt")
        geturl = GetURL()
        self.assertIs(geturl._geturl._ssl_context(), context)
        context.load_verify_locations.assert_called_once_with(
            cafile="/etc/ssl/certs/ca-certificates.crt")

    @patch('udocker.utils.curl.os.path.isfile')
    @patch('udocker.utils.curl.ssl.create_default_context')
    def test_16_ssl_insecure(self, mock_ctx, mock_isfile):
        """Test16 set_insecure disables verification without CA lookup"""
        import ssl
        context = Mock()
        mock_ctx.return_value = context
        geturl = GetURL()
        geturl.set_insecure(True)
        self.assertIs(geturl._geturl._ssl_context(), context)
        self.assertFalse(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)
        self.assertFalse(mock_isfile.called)


if __name__ == '__main__':
    main()

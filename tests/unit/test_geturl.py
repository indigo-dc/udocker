#!/usr/bin/env python

# -*- coding: utf-8 -*-
"""
udocker unit tests: GetURL
"""

from unittest import TestCase, main
from unittest.mock import patch
from udocker.config import Config
from udocker.utils.curl import GetURL
from udocker.utils.curl import GetURLurllib
from udocker.utils.curl import GetURLexeCurl
import collections

collections.Callable = collections.abc.Callable


class GetURLTestCase(TestCase):
    """Test GetURL() selects and delegates the HTTP backend."""

    def setUp(self):
        Config().getconf()
        Config().conf['timeout'] = 1
        Config().conf['ctimeout'] = 1
        Config().conf['download_timeout'] = 1
        Config().conf['http_agent'] = ""
        Config().conf['http_proxy'] = ""
        Config().conf['http_insecure'] = 0
        Config().conf['use_curl_executable'] = ""

    def tearDown(self):
        pass

    def _get(self, *args, **kwargs):
        """Mock backend get()."""
        return args[0]

    @patch('udocker.utils.curl.Msg')
    def test_01_init_urllib(self, mock_msg):
        """Test01 GetURL() uses the standard library by default."""
        mock_msg.level = 0
        geturl = GetURL()
        self.assertIsInstance(geturl._geturl, GetURLurllib)
        self.assertTrue(geturl.cache_support)
        self.assertEqual(geturl.ctimeout, Config().conf['ctimeout'])
        self.assertEqual(geturl.insecure, Config().conf['http_insecure'])

    @patch('udocker.utils.curl.Msg')
    @patch.object(GetURLexeCurl, 'is_available')
    def test_02_force_curl_executable(self, mock_exe, mock_msg):
        """Test02 UDOCKER_USE_CURL_EXECUTABLE selects the curl cli."""
        mock_msg.level = 0
        mock_exe.return_value = True
        Config().conf['use_curl_executable'] = "curl"
        geturl = GetURL()
        self.assertIsInstance(geturl._geturl, GetURLexeCurl)
        self.assertTrue(geturl.cache_support)

        mock_exe.return_value = False
        with self.assertRaises(NameError):
            GetURL()

    @patch('udocker.utils.curl.Msg')
    @patch.object(GetURLexeCurl, 'is_available')
    def test_03_socks_proxy_uses_curl(self, mock_exe, mock_msg):
        """Test03 SOCKS proxies fall back to the curl cli."""
        mock_msg.level = 0
        mock_exe.return_value = True
        Config().conf['http_proxy'] = "socks5://user:pass@127.0.0.1:1080"
        geturl = GetURL()
        self.assertIsInstance(geturl._geturl, GetURLexeCurl)
        self.assertTrue(geturl.cache_support)

        mock_exe.return_value = False
        with self.assertRaises(NameError):
            GetURL()

    @patch('udocker.utils.curl.Msg')
    @patch.object(GetURLexeCurl, 'is_available')
    @patch('udocker.utils.curl.urllib.request.getproxies')
    def test_04_socks_proxy_from_env(self, mock_proxies, mock_exe, mock_msg):
        """Test04 a SOCKS proxy in the environment uses the curl cli."""
        mock_msg.level = 0
        mock_exe.return_value = True
        mock_proxies.return_value = {"https": "socks5://127.0.0.1:1080"}
        geturl = GetURL()
        self.assertIsInstance(geturl._geturl, GetURLexeCurl)

    @patch('udocker.utils.curl.Msg')
    @patch.object(GetURLexeCurl, 'is_available')
    @patch.object(GetURLurllib, 'is_available')
    def test_05_urllib_unavailable(self, mock_urllib, mock_exe, mock_msg):
        """Test05 fall back to curl when urllib is unavailable."""
        mock_msg.level = 0
        mock_urllib.return_value = False
        mock_exe.return_value = True
        geturl = GetURL()
        self.assertIsInstance(geturl._geturl, GetURLexeCurl)

        mock_exe.return_value = False
        with self.assertRaises(NameError):
            GetURL()

    def test_06_get_content_length(self):
        """Test06 GetURL().get_content_length()."""
        hdr = type('test', (object,), {})()
        hdr.data = {"content-length": 10, }
        geturl = GetURL()
        self.assertEqual(geturl.get_content_length(hdr), 10)

        hdr = type('test', (object,), {})()
        hdr.data = {"content-length": dict(), }
        geturl = GetURL()
        self.assertEqual(geturl.get_content_length(hdr), -1)

    def test_07_set_insecure(self):
        """Test07 GetURL().set_insecure()."""
        geturl = GetURL()
        geturl.set_insecure()
        self.assertEqual(geturl.insecure, True)
        self.assertEqual(geturl._geturl.insecure, True)

        geturl = GetURL()
        geturl.set_insecure(False)
        self.assertEqual(geturl.insecure, False)
        self.assertEqual(geturl._geturl.insecure, False)

    def test_08_set_proxy(self):
        """Test08 GetURL().set_proxy()."""
        geturl = GetURL()
        geturl.set_proxy("http://host")
        self.assertEqual(geturl.http_proxy, "http://host")
        self.assertEqual(geturl._geturl.http_proxy, "http://host")

    def test_09_get(self):
        """Test09 GetURL().get()."""
        geturl = GetURL()
        self.assertRaises(TypeError, geturl.get)

        geturl = GetURL()
        geturl._geturl = type('test', (object,), {})()
        geturl._geturl.get = self._get
        self.assertEqual(geturl.get("http://host"), "http://host")

    def test_10_post(self):
        """Test10 GetURL().post()."""
        geturl = GetURL()
        self.assertRaises(TypeError, geturl.post)
        self.assertRaises(TypeError, geturl.post, "http://host")

        geturl = GetURL()
        geturl._geturl = type('test', (object,), {})()
        geturl._geturl.get = self._get
        status = geturl.post("http://host", {"DATA": 1, })
        self.assertEqual(status, "http://host")

    def test_11_get_status_code(self):
        """Test11 GetURL().get_status_code()."""
        geturl = GetURL()
        self.assertEqual(geturl.get_status_code(
            "HTTP-Version 400 Reason-Phrase"), 400)
        self.assertEqual(geturl.get_status_code(
            "HTTP-Version Reason-Phrase"), 400)
        self.assertEqual(geturl.get_status_code(""), 404)


if __name__ == '__main__':
    main()

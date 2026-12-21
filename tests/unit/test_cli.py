#!/usr/bin/env python

# -*- coding: utf-8 -*-
"""
udocker unit tests: UdockerCLI
"""

import os
import shutil
import stat
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, patch
from udocker.config import Config
from udocker.cmdparser import CmdParser
from udocker.cli import UdockerCLI
from udocker.cli import _docker_ports
from udocker.container.dockerfile import DockerfileParser as RealDockerfileParser
import collections

collections.Callable = collections.abc.Callable
BUILTIN = "builtins"
BOPEN = BUILTIN + '.open'


class UdockerCLITestCase(TestCase):
    """Test UdockerTestCase() command line interface."""

    def setUp(self):
        Config().getconf()
        Config().conf['hostauth_list'] = ("/etc/passwd", "/etc/group")
        Config().conf['cmd'] = "/bin/bash"
        Config().conf['cpu_affinity_exec_tools'] = \
            (["numactl", "-C", "%s", "--", ],
             ["taskset", "-c", "%s", ])
        Config().conf['valid_host_env'] = "HOME"
        Config().conf['username'] = "user"
        Config().conf['userhome'] = "/"
        Config().conf['oskernel'] = "4.8.13"
        Config().conf['location'] = ""
        Config().conf['keystore'] = "KEYSTORE"

        str_local = 'udocker.container.localrepo.LocalRepository'
        self.lrepo = patch(str_local)
        self.local = self.lrepo.start()
        self.mock_lrepo = Mock()
        self.local.return_value = self.mock_lrepo

    def tearDown(self):
        self.lrepo.stop()

    @patch('udocker.cli.LocalFileAPI')
    @patch('udocker.cli.KeyStore')
    @patch('udocker.cli.DockerIoAPI')
    def test_01_init(self, mock_dockerio, mock_ks, mock_lfapi):
        """Test01 UdockerCLI() constructor."""
        # Test Config().conf['keystore'] starts with /
        Config().conf['keystore'] = "/xxx"
        UdockerCLI(self.local)
        self.assertTrue(mock_dockerio.called)
        self.assertTrue(mock_lfapi.called)

        # Test Config().conf['keystore'] does not starts with /
        Config().conf['keystore'] = "xx"
        UdockerCLI(self.local)
        self.assertTrue(mock_ks.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.FileUtil.isdir')
    def test_02__cdrepo(self, mock_isdir, mock_dockerio):
        """Test02 UdockerCLI()._cdrepo()."""
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc._cdrepo(cmdp)
        self.assertFalse(status)
        self.assertFalse(mock_isdir.called)

        argv = ["udocker"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_isdir.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc._cdrepo(cmdp)
        self.assertFalse(status)
        self.assertTrue(mock_isdir.called)

        argv = ["udocker"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_isdir.return_value = True
        self.local.setup.return_value = None
        udoc = UdockerCLI(self.local)
        status = udoc._cdrepo(cmdp)
        self.assertTrue(status)
        self.assertTrue(self.local.setup.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.DockerIoAPI.is_repo_name')
    @patch('udocker.cli.Msg')
    def test_03__check_imagespec(self, mock_msg, mock_reponame,
                                 mock_dockerio):
        """Test03 UdockerCLI()._check_imagespec()."""
        mock_msg.level = 0
        mock_reponame.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc._check_imagespec("")
        self.assertEqual(status, (None, None))

        mock_reponame.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc._check_imagespec("AAA")
        self.assertEqual(status, ("AAA", "latest"))

        mock_reponame.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc._check_imagespec("AAA:45")
        self.assertEqual(status, ("AAA", "45"))

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.DockerIoAPI.is_repo_name')
    @patch('udocker.cli.Msg')
    def test_04__check_imagerepo(self, mock_msg, mock_reponame,
                                 mock_dockerio):
        """Test04 UdockerCLI()._check_imagerepo()."""
        mock_msg.level = 0
        mock_reponame.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc._check_imagerepo("")
        self.assertEqual(status, None)

        mock_reponame.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc._check_imagerepo("AAA")
        self.assertEqual(status, "AAA")

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_05__set_repository(self, mock_msg, mock_dockerio):
        """Test05 UdockerCLI()._set_repository()."""
        mock_msg.level = 0
        regist = "registry.io"
        idxurl = "dockerhub.io"
        imgrepo = "dockerhub.io/myimg:1.2"
        mock_dockerio.set_proxy.return_value = None
        mock_dockerio.set_registry.side_effect = [None, None, None, None]
        mock_dockerio.set_index.side_effect = [None, None, None, None]
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc._set_repository(regist, idxurl, imgrepo, True)
        self.assertTrue(status)
        self.assertTrue(mock_dockerio.set_proxy.called)
        self.assertTrue(mock_dockerio.set_registry.called)
        self.assertTrue(mock_dockerio.set_index.called)

        regist = ""
        idxurl = ""
        imgrepo = "https://dockerhub.io/myimg:1.2"
        mock_dockerio.set_proxy.return_value = None
        mock_dockerio.set_registry.side_effect = [None, None, None, None]
        mock_dockerio.set_index.side_effect = [None, None, None, None]
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc._set_repository(regist, idxurl, imgrepo, False)
        self.assertTrue(status)

    @patch('udocker.cli.DockerIoAPI')
    def test_06__split_imagespec(self, mock_dockerio):
        """Test06 UdockerCLI()._split_imagespec()."""
        imgrepo = ""
        res = ("", "", "", "")
        udoc = UdockerCLI(self.local)
        status = udoc._split_imagespec(imgrepo)
        self.assertEqual(status, res)

        imgrepo = "dockerhub.io/myimg:1.2"
        res = ("", "dockerhub.io", "myimg", "1.2")
        udoc = UdockerCLI(self.local)
        status = udoc._split_imagespec(imgrepo)
        self.assertEqual(status, res)

        imgrepo = "https://dockerhub.io/myimg:1.2"
        res = ("https:", "dockerhub.io", "myimg", "1.2")
        udoc = UdockerCLI(self.local)
        status = udoc._split_imagespec(imgrepo)
        self.assertEqual(status, res)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.os.path.exists')
    @patch('udocker.cli.Msg')
    def test_07_do_mkrepo(self, mock_msg, mock_exists, mock_dockerio):
        """Test07 UdockerCLI().do_mkrepo()."""
        mock_msg.level = 0

        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_exists.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_mkrepo(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(mock_exists.called)

        argv = ["udocker", "mkrepo"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_exists.return_value = False
        self.local.setup.return_value = None
        self.local.create_repo.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_mkrepo(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_exists.called)
        self.assertTrue(self.local.setup.called)
        self.assertTrue(self.local.create_repo.called)

        argv = ["udocker", "mkrepo"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_exists.return_value = False
        self.local.setup.return_value = None
        self.local.create_repo.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_mkrepo(cmdp)
        self.assertEqual(status, 0)

    # def test_08__search_print_lines(self):
    #     """Test08 UdockerCLI()._search_print_lines()."""

    # @patch('cli.DockerIoAPI.search_get_page')
    # @patch('cli.HostInfo.termsize')
    # def test_09__search_repositories(self, mock_termsz, mock_doiasearch):
    #     """Test09 UdockerCLI()._search_repositories()."""
    #     repo_list = [{"count": 1, "next": "", "previous": "",
    #                   "results": [
    #                       {
    #                           "repo_name": "lipcomputing/ipyrad",
    #                           "short_description": "Docker to run ipyrad",
    #                           "star_count": 0,
    #                           "pull_count": 188,
    #                           "repo_owner": "",
    #                           "is_automated": True,
    #                           "is_official": False
    #                       }]}]
    #     mock_termsz.return_value = (40, "")
    #     mock_doiasearch.return_value = repo_list
    #     udoc = UdockerCLI(self.local)
    #     status = udoc._search_repositories("ipyrad")
    #     self.assertEqual(status, 0)

    @patch('udocker.cli.DockerIoAPI')
    def test_10__list_tags(self, mock_dockerio):
        """Test10 UdockerCLI()._list_tags()."""
        mock_dockerio.get_tags.return_value = ["t1"]
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc._list_tags("t1")
        self.assertEqual(status, 0)

        mock_dockerio.get_tags.return_value = None
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc._list_tags("t1")
        self.assertEqual(status, 1)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.KeyStore.get')
    @patch.object(UdockerCLI, '_search_repositories')
    @patch.object(UdockerCLI, '_list_tags')
    @patch.object(UdockerCLI, '_split_imagespec')
    @patch.object(UdockerCLI, '_set_repository')
    def test_11_do_search(self, mock_setrepo, mock_split, mock_listtags,
                          mock_searchrepo, mock_ksget, mock_dockerio):
        """Test11 UdockerCLI().do_search()."""
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_search(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "search", "--list-tags", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_setrepo.return_value = None
        mock_split.return_value = ("d1", "d2", "ipyrad", "d3")
        mock_dockerio.search_init.return_value = None
        mock_ksget.return_value = "v2token1"
        mock_dockerio.set_v2_login_token.return_value = None
        mock_listtags.return_value = ["t1", "t2"]
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc.do_search(cmdp)
        self.assertEqual(status, ["t1", "t2"])
        self.assertTrue(mock_setrepo.called)
        self.assertTrue(mock_dockerio.search_init.called)
        self.assertTrue(mock_ksget.called)
        self.assertTrue(mock_dockerio.set_v2_login_token.called)
        self.assertTrue(mock_listtags.called)

        argv = ["udocker", "search", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_setrepo.return_value = None
        mock_split.return_value = ("d1", "d2", "ipyrad", "d3")
        mock_dockerio.search_init.return_value = None
        mock_ksget.return_value = "v2token1"
        mock_dockerio.set_v2_login_token.return_value = None
        mock_searchrepo.return_value = 0
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc.do_search(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_searchrepo.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    @patch('udocker.cli.LocalFileAPI.load')
    @patch.object(UdockerCLI, '_check_imagerepo')
    def test_12_do_load(self, mock_chkimg, mock_load, mock_msg,
                        mock_dockerio):
        """Test12 UdockerCLI().do_load()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_load(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "load", "-i", "ipyrad", "ipyimg"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_load(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(mock_load.called)

        argv = ["udocker", "load", "-i", "ipyrad", "ipyimg"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = True
        mock_load.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_load(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_load.called)

        argv = ["udocker", "load", "-i", "ipyrad", "ipyimg"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = True
        mock_load.return_value = ['docker-repo1', 'docker-repo2']
        udoc = UdockerCLI(self.local)
        status = udoc.do_load(cmdp)
        self.assertEqual(status, 0)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    @patch('udocker.cli.os.path.isdir')
    @patch('udocker.cli.LocalFileAPI.save')
    @patch.object(UdockerCLI, '_check_imagespec')
    def test_13_do_save(self, mock_chkimg, mock_save, mock_isdir,
                        mock_msg, mock_dockerio):
        """Test13 UdockerCLI().do_save()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_save(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "save", "-o", "ipyrad", "ipyimg:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_isdir.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_save(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_isdir.called)
        self.assertFalse(mock_chkimg.called)
        self.assertFalse(mock_save.called)

        argv = ["udocker", "save", "-o", "ipyrad", "ipyimg:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_isdir.return_value = False
        mock_chkimg.return_value = ("ipyimg", "latest")
        mock_save.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_save(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_save.called)

        argv = ["udocker", "save", "-o", "ipyrad", "ipyimg:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_isdir.return_value = False
        mock_chkimg.return_value = ("ipyimg", "latest")
        mock_save.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_save(cmdp)
        self.assertTrue(mock_isdir.called)
        self.assertTrue(mock_chkimg.called)
        self.assertTrue(mock_save.called)
        self.assertEqual(status, 0)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.LocalFileAPI.import_toimage')
    @patch('udocker.cli.LocalFileAPI.import_tocontainer')
    @patch('udocker.cli.LocalFileAPI.import_clone')
    @patch('udocker.cli.Msg')
    @patch.object(UdockerCLI, '_check_imagespec')
    def test_14_do_import(self, mock_chkimg, mock_msg, mock_impclone,
                          mock_impcont, mock_impimg, mock_dockerio):
        """Test14 UdockerCLI().do_import()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_import(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(mock_chkimg.called)
        self.assertFalse(mock_impclone.called)
        self.assertFalse(mock_impcont.called)
        self.assertFalse(mock_impimg.called)

        argv = ["udocker", "import", "ipyrad.tar", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_import(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_chkimg.called)
        self.assertFalse(mock_impimg.called)

        argv = ["udocker", "import", "ipyrad.tar", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_import(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_chkimg.called)
        self.assertTrue(mock_impimg.called)

        argv = ["udocker", "import", "--clone", "ipyrad.tar", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        mock_impclone.return_value = "12345"
        udoc = UdockerCLI(self.local)
        status = udoc.do_import(cmdp)
        self.assertEqual(status, 0)
        self.assertFalse(mock_impcont.called)
        self.assertTrue(mock_impclone.called)

        argv = ["udocker", "import", "--tocontainer",
                "ipyrad.tar", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        mock_impcont.return_value = "12345"
        udoc = UdockerCLI(self.local)
        status = udoc.do_import(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_impcont.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    @patch('udocker.cli.ContainerStructure')
    def test_15_do_export(self, mock_cs, mock_msg, mock_dockerio):
        """Test15 UdockerCLI().do_export()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_export(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "export", "-o", "ipyrad.tar", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = ""
        udoc = UdockerCLI(self.local)
        status = udoc.do_export(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "export", "-o", "ipyrad.tar", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_cs.return_value.export_tofile.return_value = False
        self.local.get_container_id.return_value = "12345"
        udoc = UdockerCLI(self.local)
        status = udoc.do_export(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_cs.called)
        self.assertTrue(self.local.get_container_id.called)

        argv = ["udocker", "export", "-o", "ipyrad.tar", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_cs.return_value.export_tofile.return_value = True
        self.local.get_container_id.return_value = "12345"
        udoc = UdockerCLI(self.local)
        status = udoc.do_export(cmdp)
        self.assertEqual(status, 0)

        argv = ["udocker", "export",
                "--clone", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_cs.return_value.clone_tofile.return_value = True
        self.local.get_container_id.return_value = "12345"
        udoc = UdockerCLI(self.local)
        status = udoc.do_export(cmdp)
        self.assertEqual(status, 0)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.LocalFileAPI.clone_container')
    @patch('udocker.cli.Msg')
    def test_16_do_clone(self, mock_msg, mock_clone, mock_dockerio):
        """Test16 UdockerCLI().do_clone()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_clone(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "clone", "ipyradcont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = ""
        udoc = UdockerCLI(self.local)
        status = udoc.do_clone(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(mock_clone.called)
        self.assertTrue(self.local.get_container_id.called)

        argv = ["udocker", "clone", "ipyradcont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = "12345"
        mock_clone.return_value = "54321"
        udoc = UdockerCLI(self.local)
        status = udoc.do_clone(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_clone.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    @patch('udocker.cli.KeyStore.put')
    @patch.object(UdockerCLI, '_set_repository')
    def test_17_do_login(self, mock_setrepo, mock_ksput, mock_msg,
                         mock_dockerio):
        """Test17 UdockerCLI().do_login()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_login(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "login", "--username", "u1",
                "--password", "xx"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_setrepo.return_value = True
        mock_dockerio.get_v2_login_token.return_value = "zx1"
        mock_ksput.return_value = 1
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc.do_login(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_setrepo.called)
        self.assertTrue(mock_dockerio.get_v2_login_token.called)
        self.assertTrue(mock_ksput.called)

        argv = ["udocker", "login", "--username", "u1",
                "--password", "xx"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_setrepo.return_value = None
        mock_dockerio.get_v2_login_token.return_value = "zx1"
        mock_ksput.return_value = 0
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc.do_login(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_setrepo.called)
        self.assertTrue(mock_dockerio.get_v2_login_token.called)
        self.assertTrue(mock_ksput.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    @patch('udocker.cli.KeyStore')
    @patch.object(UdockerCLI, '_set_repository')
    def test_18_do_logout(self, mock_setrepo, mock_ks, mock_msg,
                          mock_dockerio):
        """Test18 UdockerCLI().do_logout()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_logout(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "logout", "-a"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_setrepo.return_value = None
        mock_ks.return_value.erase.return_value = 0
        udoc = UdockerCLI(self.local)
        status = udoc.do_logout(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_setrepo.called)
        self.assertTrue(mock_ks.return_value.erase.called)

        argv = ["udocker", "logout"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_setrepo.return_value = None
        mock_ks.return_value.delete.return_value = 1
        udoc = UdockerCLI(self.local)
        status = udoc.do_logout(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_setrepo.called)
        self.assertTrue(mock_ks.return_value.delete.called)

    @patch.object(UdockerCLI, '_set_repository')
    @patch.object(UdockerCLI, '_check_imagespec')
    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.KeyStore.get')
    @patch('udocker.cli.Msg')
    def test_19_do_pull(self, mock_msg, mock_ksget, mock_dockerio,
                        mock_chkimg, mock_setrepo):
        """Test19 UdockerCLI().do_pull()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc.do_pull(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "pull", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        mock_setrepo.return_value = None
        mock_ksget.return_value = "zx1"
        mock_dockerio.set_v2_login_token.return_value = None
        mock_dockerio.get.return_value = False
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc.do_pull(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_chkimg.called)
        self.assertTrue(mock_setrepo.called)
        self.assertTrue(mock_ksget.called)
        self.assertTrue(mock_dockerio.set_v2_login_token.called)
        self.assertTrue(mock_dockerio.get.called)

        argv = ["udocker", "pull", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        mock_setrepo.return_value = None
        mock_ksget.return_value = "zx1"
        mock_dockerio.set_v2_login_token.return_value = None
        mock_dockerio.get.return_value = True
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc.do_pull(cmdp)
        self.assertEqual(status, 0)

    @patch.object(UdockerCLI, '_check_imagespec')
    @patch('udocker.cli.ContainerStructure')
    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_20__create(self, mock_msg, mock_dockerio,
                        mock_cstruct, mock_chkimg):
        """Test20 UdockerCLI()._create()."""
        mock_msg.level = 0
        mock_dockerio.is_repo_name.return_value = False
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc._create("IMAGE:TAG")
        self.assertFalse(status)
        self.assertTrue(mock_msg.return_value.err.called)

        mock_dockerio.is_repo_name.return_value = True
        mock_chkimg.return_value = ("", "TAG")
        mock_cstruct.return_value.create.return_value = True
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc._create("IMAGE:TAG")
        self.assertFalse(status)

        mock_dockerio.is_repo_name.return_value = True
        mock_chkimg.return_value = ("IMAGE", "TAG")
        mock_cstruct.return_value.create.return_value = True
        udoc = UdockerCLI(self.local)
        udoc.dockerioapi = mock_dockerio
        status = udoc._create("IMAGE:TAG")
        self.assertTrue(status)

    @patch('udocker.cli.DockerIoAPI')
    @patch.object(UdockerCLI, '_create')
    @patch('udocker.cli.Msg')
    def test_21_do_create(self, mock_msg, mock_create, mock_dockerio):
        """Test21 UdockerCLI().do_create()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_create(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(mock_create.called)

        argv = ["udocker", "create", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_create.return_value = ""
        udoc = UdockerCLI(self.local)
        status = udoc.do_create(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_create.called)

        argv = ["udocker", "create", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_create.return_value = "12345"
        udoc = UdockerCLI(self.local)
        status = udoc.do_create(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.set_container_name.called)
        self.assertIn("_", self.local.set_container_name.call_args[0][1])

        argv = ["udocker", "create", "--name=mycont", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_create.return_value = "12345"
        self.local.set_container_name.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_create(cmdp)
        self.assertEqual(status, 1)
    #    self.assertTrue(self.local.set_container_name.called)

    # def test_22__get_run_options(self):
    #    """Test22 UdockerCLI()._get_run_options()"""

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.ExecutionMode')
    @patch('udocker.cli.Msg')
    @patch.object(UdockerCLI, 'do_pull')
    @patch.object(UdockerCLI, '_create')
    @patch.object(UdockerCLI, '_check_imagespec')
    def test_23_do_run(self, mock_chkimg, mock_create, mock_pull,
                       mock_msg, mock_exec, mock_dockerio):
        """Test23 UdockerCLI().do_run()."""
        mock_msg.level = 0
        mock_pull.return_value = None
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_run(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "run"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_pull.return_value = None
        udoc = UdockerCLI(self.local)
        status = udoc.do_run(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "run", "--location=/tmp/udocker", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_pull.return_value = None
        mock_exec.return_value.get_engine.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_run(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(mock_exec.return_value.get_engine.called)

        mock_pull.return_value = None
        exeng_patch = patch("udocker.engine.proot.PRootEngine")
        proot = exeng_patch.start()
        mock_proot = Mock()
        proot.return_value = mock_proot

        argv = ["udocker", "run", "--location=/tmp/udocker", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_pull.return_value = None
        mock_exec.return_value.get_engine.return_value = proot
        proot.run.return_value = 0
        udoc = UdockerCLI(self.local)
        status = udoc.do_run(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(proot.run.called)
        self.assertFalse(self.local.isprotected_container.called)

        argv = ["udocker", "run", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = ""
        mock_pull.return_value = None
        mock_exec.return_value.get_engine.return_value = proot
        proot.run.return_value = 0
        mock_chkimg.return_value = ("ipyrad", "latest")
        self.local.cd_imagerepo.return_value = True
        mock_create.return_value = "12345"
        udoc = UdockerCLI(self.local)
        status = udoc.do_run(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.get_container_id.called)
        self.assertTrue(mock_chkimg.called)
        self.assertTrue(self.local.cd_imagerepo.called)
        self.assertTrue(mock_create.called)

        exeng_patch.stop()

    @patch('udocker.cli.DockerIoAPI')
    def test_24_do_images(self, mock_dockerio):
        """Test24 UdockerCLI().do_images()."""
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_images(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "images", "-l"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_imagerepos.return_value = [("img1", "tag1")]
        self.local.isprotected_imagerepo.return_value = False
        self.local.cd_imagerepo.return_value = "/img1"
        self.local.get_layers.return_value = [("l1", 1024)]
        udoc = UdockerCLI(self.local)
        status = udoc.do_images(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.get_imagerepos.called)
        self.assertTrue(self.local.isprotected_imagerepo.called)
        self.assertTrue(self.local.cd_imagerepo.called)
        self.assertTrue(self.local.get_layers.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.ExecutionMode')
    def test_25_do_ps(self, mock_exec, mock_dockerio):
        """Test25 UdockerCLI().do_ps()."""
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_ps(cmdp)
        self.assertEqual(status, 1)

        exeng_patch = patch("udocker.engine.proot.PRootEngine")
        proot = exeng_patch.start()
        mock_proot = Mock()
        proot.return_value = mock_proot
        cdir = "/home/u1/.udocker/containers"
        argv = ["udocker", "ps", "-m", "-s"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_containers_list.return_value = [[cdir, "/", "a"]]
        mock_exec.return_value.get_engine.return_value = proot
        self.local.isprotected_container.return_value = False
        self.local.iswriteable_container.return_value = True
        self.local.get_size.return_value = 1024
        udoc = UdockerCLI(self.local)
        status = udoc.do_ps(cmdp)
        self.assertEqual(status, 0)
        exeng_patch.stop()

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_26_do_rm(self, mock_msg, mock_dockerio):
        """Test26 UdockerCLI().do_rm()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_rm(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "rm"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_rm(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(self.local.get_container_id.called)

        argv = ["udocker", "rm", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = None
        udoc = UdockerCLI(self.local)
        status = udoc.do_rm(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.get_container_id.called)
        self.assertFalse(self.local.isprotected_container.called)

        argv = ["udocker", "rm", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = "12345"
        self.local.isprotected_container.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_rm(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.isprotected_container.called)
        self.assertFalse(self.local.del_container.called)

        argv = ["udocker", "rm", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = "12345"
        self.local.isprotected_container.return_value = False
        self.local.del_container.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_rm(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.del_container.called)

        argv = ["udocker", "rm", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = "12345"
        self.local.isprotected_container.return_value = False
        self.local.del_container.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_rm(cmdp)
        self.assertEqual(status, 0)

        argv = ["udocker", "rm", "-f", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.del_container.reset_mock()
        self.local.cd_container.return_value = "container-dir"
        udoc = UdockerCLI(self.local)
        with patch('udocker.cli.supervisor.is_running', return_value=True), \
                patch.object(UdockerCLI, '_stop_container', return_value=1):
            status = udoc.do_rm(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(self.local.del_container.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    @patch.object(UdockerCLI, '_check_imagespec')
    def test_27_do_rmi(self, mock_chkimg, mock_msg, mock_dockerio):
        """Test27 UdockerCLI().do_rmi()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_rmi(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "rmi"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_rmi(cmdp)
        self.assertEqual(status, 1)
        # docker behaviour: no arguments is a usage error, no image lookup
        self.assertFalse(mock_chkimg.called)
        self.assertFalse(self.local.isprotected_imagerepo.called)

        argv = ["udocker", "rmi", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        self.local.isprotected_imagerepo.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_rmi(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.isprotected_imagerepo.called)
        self.assertFalse(self.local.del_imagerepo.called)

        argv = ["udocker", "rmi", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        self.local.isprotected_imagerepo.return_value = False
        self.local.del_imagerepo.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_rmi(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.del_imagerepo.called)

        argv = ["udocker", "rmi", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        self.local.isprotected_imagerepo.return_value = False
        self.local.del_imagerepo.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_rmi(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.del_imagerepo.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    @patch.object(UdockerCLI, '_check_imagespec')
    def test_28_do_protect(self, mock_chkimg, mock_msg, mock_dockerio):
        """Test28 UdockerCLI().do_protect()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_protect(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(self.local.get_container_id.called)

        argv = ["udocker", "protect"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = False
        mock_chkimg.return_value = ("", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_protect(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.get_container_id.called)
        self.assertTrue(mock_chkimg.called)
        self.assertFalse(self.local.protect_container.called)
        self.assertFalse(self.local.protect_imagerepo.called)

        argv = ["udocker", "protect", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = False
        mock_chkimg.return_value = ("", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_protect(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "protect", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = False
        self.local.protect_imagerepo.return_value = True
        mock_chkimg.return_value = ("ipyrad", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_protect(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.protect_imagerepo.called)

        argv = ["udocker", "protect", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = True
        self.local.protect_container.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_protect(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.get_container_id.called)
        self.assertTrue(self.local.protect_container.called)

        argv = ["udocker", "protect", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = True
        self.local.protect_container.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_protect(cmdp)
        self.assertEqual(status, 1)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    @patch.object(UdockerCLI, '_check_imagespec')
    def test_29_do_unprotect(self, mock_chkimg, mock_msg, mock_dockerio):
        """Test29 UdockerCLI().do_unprotect()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_unprotect(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(self.local.get_container_id.called)

        argv = ["udocker", "protect"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = False
        mock_chkimg.return_value = ("", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_unprotect(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.get_container_id.called)
        self.assertTrue(mock_chkimg.called)
        self.assertFalse(self.local.unprotect_container.called)
        self.assertFalse(self.local.unprotect_imagerepo.called)

        argv = ["udocker", "protect", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = False
        mock_chkimg.return_value = ("", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_unprotect(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "protect", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = False
        self.local.unprotect_imagerepo.return_value = True
        mock_chkimg.return_value = ("ipyrad", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_unprotect(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.unprotect_imagerepo.called)

        argv = ["udocker", "protect", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = True
        self.local.unprotect_container.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_unprotect(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.get_container_id.called)
        self.assertTrue(self.local.unprotect_container.called)

        argv = ["udocker", "protect", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = True
        self.local.unprotect_container.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_unprotect(cmdp)
        self.assertEqual(status, 1)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_30_do_name(self, mock_msg, mock_dockerio):
        """Test30 UdockerCLI().do_name()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_name(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "name"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_name(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.get_container_id.called)
        self.assertFalse(self.local.set_container_name.called)

        argv = ["udocker", "name", "12345", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = True
        self.local.set_container_name.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_name(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.set_container_name.called)

        argv = ["udocker", "name", "12345", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = True
        self.local.set_container_name.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_name(cmdp)
        self.assertEqual(status, 0)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_31_do_rename(self, mock_msg, mock_dockerio):
        """Test31 UdockerCLI().do_rename()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_rename(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "rename", "contname", "newname"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.side_effect = ["", ""]
        udoc = UdockerCLI(self.local)
        status = udoc.do_rename(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.get_container_id.call_count, 1)

        argv = ["udocker", "rename", "contname", "newname"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.side_effect = ["123", "543"]
        udoc = UdockerCLI(self.local)
        status = udoc.do_rename(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.get_container_id.call_count, 2)

        argv = ["udocker", "rename", "contname", "newname"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.side_effect = ["123", ""]
        self.local.del_container_name.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_rename(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.del_container_name.called)
        self.assertFalse(self.local.set_container_name.called)

        argv = ["udocker", "rename", "contname", "newname"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.side_effect = ["123", ""]
        self.local.del_container_name.return_value = True
        self.local.set_container_name.side_effect = [False, True]
        udoc = UdockerCLI(self.local)
        status = udoc.do_rename(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.set_container_name.call_count, 2)

        argv = ["udocker", "rename", "contname", "newname"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.side_effect = ["123", ""]
        self.local.del_container_name.return_value = True
        self.local.set_container_name.side_effect = [True, True]
        udoc = UdockerCLI(self.local)
        status = udoc.do_rename(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.set_container_name.call_count, 1)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_32_do_rmname(self, mock_msg, mock_dockerio):
        """Test32 UdockerCLI().do_rmname()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_rmname(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "rmname"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_rmname(cmdp)
        self.assertEqual(status, 1)
        self.assertFalse(self.local.del_container_name.called)

        argv = ["udocker", "rmname", "contname"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.del_container_name.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_rmname(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.del_container_name.called)

        argv = ["udocker", "rmname", "contname"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.del_container_name.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_rmname(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(self.local.del_container_name.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch.object(UdockerCLI, '_check_imagespec')
    @patch('udocker.cli.json.dumps')
    @patch('udocker.cli.ContainerStructure.get_container_attr')
    @patch('udocker.cli.Msg')
    def test_33_do_inspect(self, mock_msg, mock_csattr, mock_jdump,
                           mock_chkimg, mock_dockerio):
        """Test33 UdockerCLI().do_inspect()."""
        cont_insp = {
            "architecture": "amd64",
            "config": {
                "AttachStderr": False,
                "AttachStdin": False,
                "AttachStdout": False,
                "Cmd": [
                    "/bin/bash"
                ],
                "Domainname": "",
                "Entrypoint": None,
                "Env": [
                    "PATH=/usr/local/sbin"
                ],
                "Hostname": "",
                "Image": "sha256:05725a",
                "Labels": {
                    "org.opencontainers.image.vendor": "CentOS"
                },
                "WorkingDir": ""
            },
            "container": "c171c",
            "container_config": {
                "ArgsEscaped": True,
                "Cmd": ["/bin/sh", "-c"],
                "Domainname": "",
                "Env": [
                    "PATH=/usr/local/sbin"
                ],
                "Hostname": "c171c5a1528a",
                "Image": "sha256:05725a",
                "Labels": {
                    "org.label-schema.license": "GPLv2",
                    "org.label-schema.name": "CentOS Base Image",
                    "org.opencontainers.image.vendor": "CentOS"
                },
                "WorkingDir": ""
            },
            "created": "2020-05-05T21",
            "docker_version": "18.09.7",
            "id": "e72c1",
            "os": "linux",
            "parent": "61dc7"
        }

        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = ""
        udoc = UdockerCLI(self.local)
        status = udoc.do_inspect(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "inspect"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = ""
        mock_chkimg.return_value = ("", "latest")
        self.local.cd_imagerepo.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_inspect(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "inspect", "ipyrad:latest"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = ""
        mock_chkimg.return_value = ("ipyrad", "latest")
        self.local.cd_imagerepo.return_value = True
        self.local.get_image_attributes.return_value = (cont_insp, "")
        mock_jdump.return_value = cont_insp
        udoc = UdockerCLI(self.local)
        status = udoc.do_inspect(cmdp)
        self.assertEqual(status, 0)

        argv = ["udocker", "inspect", "-p", "123"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.get_container_id.return_value = "123"
        mock_chkimg.return_value = ("ipyrad", "latest")
        self.local.cd_imagerepo.return_value = True
        self.local.get_image_attributes.return_value = (cont_insp, "")
        mock_csattr.return_value = ("/ROOT/cont", cont_insp)
        mock_jdump.return_value = cont_insp
        udoc = UdockerCLI(self.local)
        status = udoc.do_inspect(cmdp)
        self.assertEqual(status, 0)

    @patch('udocker.cli.DockerIoAPI')
    @patch.object(UdockerCLI, '_check_imagespec')
    @patch('udocker.cli.Msg')
    def test_34_do_verify(self, mock_msg, mock_chkimg, mock_dockerio):
        """Test34 UdockerCLI().do_verify()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        udoc = UdockerCLI(self.local)
        status = udoc.do_verify(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "verify", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        self.local.cd_imagerepo.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_verify(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "verify", "ipyrad"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.return_value = ("ipyrad", "latest")
        self.local.cd_imagerepo.return_value = True
        self.local.verify_image.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_verify(cmdp)
        self.assertEqual(status, 0)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.ExecutionMode')
    @patch('udocker.cli.NvidiaMode')
    @patch('udocker.cli.FileUtil.rchmod')
    @patch('udocker.cli.MountPoint')
    @patch('udocker.cli.FileBind')
    @patch('udocker.cli.Msg')
    def test_35_do_setup(self, mock_msg, mock_fb, mock_mp,
                         mock_furchmod, mock_nv, mock_execm, mock_dockerio):
        """Test35 UdockerCLI().do_setup()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_setup(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "setup"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.cd_container.return_value = ""
        udoc = UdockerCLI(self.local)
        status = udoc.do_setup(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.cd_container.called)

        argv = ["udocker", "setup", "--execmode=P2", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.cd_container.return_value = "/ROOT/cont1"
        self.local.isprotected_container.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_setup(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.isprotected_container.called)

        argv = ["udocker", "setup", "--execmode=P2",
                "--purge", "--fixperm", "--nvidia", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.cd_container.return_value = "/ROOT/cont1"
        self.local.isprotected_container.return_value = False
        mock_msg.level = 0
        mock_fb.return_value.restore.return_value = None
        mock_mp.return_value.restore.return_value = None
        mock_furchmod.return_value = None
        mock_nv.return_value.set_mode.return_value = None
        mock_execm.return_value.set_mode.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_setup(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_fb.return_value.restore.called)
        self.assertTrue(mock_mp.return_value.restore.called)
        self.assertTrue(mock_furchmod.called)
        self.assertTrue(mock_nv.return_value.set_mode.called)
        self.assertTrue(mock_execm.return_value.set_mode.called)

        argv = ["udocker", "setup", "--execmode=P2",
                "--purge", "--fixperm", "--nvidia", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.cd_container.return_value = "/ROOT/cont1"
        self.local.isprotected_container.return_value = False
        mock_msg.level = 0
        mock_fb.return_value.restore.return_value = None
        mock_mp.return_value.restore.return_value = None
        mock_furchmod.return_value = None
        mock_nv.return_value.set_mode.return_value = None
        mock_execm.return_value.set_mode.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_setup(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "setup", "mycont"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        self.local.cd_container.return_value = "/ROOT/cont1"
        self.local.isprotected_container.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_setup(cmdp)
        self.assertEqual(status, 0)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.UdockerTools')
    @patch('udocker.cli.Msg')
    def test_36_do_install(self, mock_msg, mock_utools, mock_dockerio):
        """Test36 UdockerCLI().do_install()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_install(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "install", "--force", "--purge"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_utools.return_value.purge.return_value = None
        mock_utools.return_value.install.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_install(cmdp)
        self.assertEqual(status, 1)

        argv = ["udocker", "install", "--force", "--purge"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_utools.return_value.purge.return_value = None
        mock_utools.return_value.install.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_install(cmdp)
        self.assertEqual(status, 0)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_37_do_showconf(self, mock_msg, mock_dockerio):
        """Test37 UdockerCLI().do_showconf()."""
        mock_msg.level = 0
        argv = ["udocker", "showconf"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_showconf(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_msg.return_value.out.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_38_do_version(self, mock_msg, mock_dockerio):
        """Test38 UdockerCLI().do_version()."""
        mock_msg.level = 0
        argv = ["udocker", "version"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_version(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_msg.return_value.out.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_39_do_help(self, mock_msg, mock_dockerio):
        """Test39 UdockerCLI().do_help()."""
        mock_msg.level = 0
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_help(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_msg.return_value.out.called)

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    @patch('udocker.cli.os.path.isfile')
    @patch('udocker.cli.FileUtil')
    @patch('udocker.cli.ContainerBuilder')
    @patch('udocker.cli.DockerfileParser')
    @patch.object(UdockerCLI, '_create')
    @patch.object(UdockerCLI, '_check_imagespec')
    def test_40_do_build(self, mock_chkimg, mock_create, mock_dfparser,
                         mock_cbuilder, mock_fu, mock_isfile, mock_msg,
                         mock_dockerio):
        """Test40 UdockerCLI().do_build()."""
        mock_msg.level = 0
        # split_stages() is pure instruction-list logic, exercise the
        # real implementation instead of stubbing it out
        mock_dfparser.split_stages = RealDockerfileParser.split_stages

        # -h : leftover general option triggers syntax error
        argv = ["udocker", "-h"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        udoc = UdockerCLI(self.local)
        status = udoc.do_build(cmdp)
        self.assertEqual(status, 1)

        # build context directory does not exist
        argv = ["udocker", "build", "-t", "myrepo/myimage:latest", "/nodir"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_fu.return_value.isdir.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_build(cmdp)
        self.assertEqual(status, 1)

        # Dockerfile not found
        argv = ["udocker", "build", "-t", "myrepo/myimage:latest", "."]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_fu.return_value.isdir.return_value = True
        mock_isfile.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_build(cmdp)
        self.assertEqual(status, 1)

        # image tag already exists and --force not given
        argv = ["udocker", "build", "-t", "myrepo/myimage:latest", "."]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_fu.return_value.isdir.return_value = True
        mock_isfile.return_value = True
        mock_chkimg.side_effect = [("myrepo/myimage", "latest")]
        self.local.cd_imagerepo.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_build(cmdp)
        self.assertEqual(status, 1)

        # Dockerfile does not start with FROM
        argv = ["udocker", "build", "."]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_fu.return_value.isdir.return_value = True
        mock_isfile.return_value = True
        mock_chkimg.side_effect = None
        mock_dfparser.return_value.parse.return_value = [("RUN", "echo hi")]
        udoc = UdockerCLI(self.local)
        status = udoc.do_build(cmdp)
        self.assertEqual(status, 1)

        # FROM scratch is not supported
        argv = ["udocker", "build", "."]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_dfparser.return_value.parse.return_value = [("FROM", "scratch")]
        udoc = UdockerCLI(self.local)
        status = udoc.do_build(cmdp)
        self.assertEqual(status, 1)

        # successful build without --tag: prints the container id
        argv = ["udocker", "build", "."]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_dfparser.return_value.parse.return_value = [
            ("FROM", "busybox:latest"), ("RUN", "echo hi")]
        mock_chkimg.side_effect = [("busybox", "latest")]
        self.local.cd_imagerepo.return_value = True
        mock_create.return_value = "CONTAINERID"
        mock_cbuilder.return_value.run_instructions.return_value = True
        udoc = UdockerCLI(self.local)
        status = udoc.do_build(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_cbuilder.return_value.run_instructions.called)
        self.assertFalse(mock_cbuilder.return_value.commit.called)

        # RUN instruction fails: build container is deleted, error returned
        argv = ["udocker", "build", "."]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.side_effect = [("busybox", "latest")]
        mock_create.return_value = "CONTAINERID"
        mock_cbuilder.return_value.run_instructions.return_value = False
        udoc = UdockerCLI(self.local)
        status = udoc.do_build(cmdp)
        self.assertEqual(status, 1)
        self.assertTrue(self.local.del_container.called)

        # successful build with --tag: image is committed, container removed
        argv = ["udocker", "build", "-t", "myrepo/myimage:latest", "."]
        cmdp = CmdParser()
        cmdp.parse(argv)
        mock_chkimg.side_effect = [("myrepo/myimage", "latest"),
                                   ("busybox", "latest")]
        self.local.cd_imagerepo.side_effect = \
            lambda repo, tag: repo != "myrepo/myimage"
        mock_create.return_value = "CONTAINERID"
        mock_cbuilder.return_value.run_instructions.return_value = True
        mock_cbuilder.return_value.commit.return_value = True
        self.local.del_container.reset_mock()
        udoc = UdockerCLI(self.local)
        status = udoc.do_build(cmdp)
        self.assertEqual(status, 0)
        self.assertTrue(mock_cbuilder.return_value.commit.called)
        self.assertTrue(self.local.del_container.called)

    def test_41_tmpfs_mounts(self):
        """Test41 --tmpfs and --mount type=tmpfs become volume binds."""
        opt = {"mount": ["type=tmpfs,target=/run,tmpfs-mode=0755"]}
        self.assertEqual(UdockerCLI._expand_mounts(opt), "")
        self.assertEqual(opt["tmpfs"], ["/run:mode=0755"])

        opt = {"mount": ["type=tmpfs,target=/run,tmpfs-size=64m"]}
        self.assertEqual(UdockerCLI._expand_mounts(opt), "")
        self.assertEqual(opt["tmpfs"], ["/run:size=64m"])

        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        opt = {"tmpfs": ["/run:mode=0750"]}
        self.assertTrue(UdockerCLI._setup_tmpfs(opt, base))
        self.assertEqual(len(opt["vol"]), 1)
        (host_path, target) = opt["vol"][0].rsplit(":", 1)
        self.assertEqual(target, "/run")
        self.assertTrue(os.path.isdir(host_path))
        self.assertEqual(stat.S_IMODE(os.stat(host_path).st_mode), 0o750)

        with open(os.path.join(host_path, "x"), "w") as handle:
            handle.write("x")
        self.assertTrue(UdockerCLI._setup_tmpfs({"tmpfs": ["/run"]}, base))
        self.assertFalse(os.path.exists(os.path.join(host_path, "x")))

    def test_42_resource_limits(self):
        """Test42 docker resource flags become ulimit/nice values."""
        opt = {"memory": "64m"}
        self.assertEqual(UdockerCLI._apply_resource_limits(opt), "")
        self.assertIn("as=67108864", opt["ulimit"])

        opt = {"pidslimit": "50"}
        self.assertEqual(UdockerCLI._apply_resource_limits(opt), "")
        self.assertEqual(opt["pids"], 50)
        self.assertEqual(opt["ulimit"], [])

        opt = {"pidslimit": "-1"}
        self.assertEqual(UdockerCLI._apply_resource_limits(opt), "")
        self.assertEqual(opt["ulimit"], [])

        opt = {"cpus": "0.5"}
        self.assertEqual(UdockerCLI._apply_resource_limits(opt), "")
        self.assertEqual(opt["cpus"], 0.5)

        opt = {"cpushares": "512"}
        self.assertEqual(UdockerCLI._apply_resource_limits(opt), "")
        self.assertEqual(opt["nice"], 10)

        opt = {"cpuquota": "50000", "cpuperiod": "100000"}
        self.assertEqual(UdockerCLI._apply_resource_limits(opt), "")
        self.assertEqual(opt["cpus"], 0.5)

        opt = {"cpuquota": "25000"}
        self.assertEqual(UdockerCLI._apply_resource_limits(opt), "")
        self.assertEqual(opt["cpus"], 0.25)

        opt = {"cpuquota": "-1"}
        self.assertEqual(UdockerCLI._apply_resource_limits(opt), "")
        self.assertNotIn("cpus", opt)

        self.assertEqual(
            UdockerCLI._apply_resource_limits({"cpus": "1",
                                               "cpuquota": "50000"}),
            "conflicting --cpus and --cpu-quota")
        self.assertEqual(
            UdockerCLI._apply_resource_limits({"cpuquota": "50000",
                                               "cpuperiod": "0"}),
            "invalid --cpu-period: 0")
        self.assertEqual(
            UdockerCLI._apply_resource_limits({"cpuquota": "x"}),
            "invalid --cpu-quota: x")

        self.assertEqual(
            UdockerCLI._apply_resource_limits({"memory": "nope"}),
            "invalid --memory: invalid size: nope")
        self.assertEqual(
            UdockerCLI._apply_resource_limits({"pidslimit": "x"}),
            "invalid --pids-limit: x")
        self.assertEqual(UdockerCLI._apply_resource_limits({}), "")

    def test_43_update_changes(self):
        """Test43 update validates memory, pids, cpus, shares, restart."""
        argv = ["udocker", "update", "--memory=64m", "--pids-limit=50",
                "--cpus=0.5", "--cpuset-cpus=0-1", "-c=512",
                "--restart=on-failure:3", "ct"]
        cmdp = CmdParser()
        cmdp.parse(argv)
        (changes, error) = UdockerCLI._update_changes(cmdp)
        self.assertEqual(error, "")
        self.assertEqual(changes, {"memory": 67108864, "pids": 50,
                                   "cpus": 0.5, "cpuset": "0-1",
                                   "cpu_shares": 512,
                                   "restart": "on-failure:3"})

        cmdp = CmdParser()
        cmdp.parse(["udocker", "update", "--pids-limit=-1", "ct"])
        (changes, error) = UdockerCLI._update_changes(cmdp)
        self.assertEqual((changes, error), ({"pids": -1}, ""))

        cmdp = CmdParser()
        cmdp.parse(["udocker", "update", "--cpu-quota=50000",
                    "--cpu-period=100000", "ct"])
        (changes, error) = UdockerCLI._update_changes(cmdp)
        self.assertEqual((changes, error), ({"cpus": 0.5}, ""))

        cmdp = CmdParser()
        cmdp.parse(["udocker", "update", "--cpus=1", "--cpu-quota=50000",
                    "ct"])
        (changes, error) = UdockerCLI._update_changes(cmdp)
        self.assertIn("conflicting", error)
        self.assertEqual(changes, {"cpus": 1.0})

        for (flag, value) in (("--memory", "x"), ("--pids-limit", "0"),
                              ("--cpus", "-1"), ("--cpu-shares", "x"),
                              ("--cpu-quota", "x"),
                              ("--cpuset-cpus", "2-1"),
                              ("--restart", "sometimes")):
            cmdp = CmdParser()
            cmdp.parse(["udocker", "update",
                        "%s=%s" % (flag, value), "ct"])
            (changes, error) = UdockerCLI._update_changes(cmdp)
            self.assertTrue(error, (flag, value))
            self.assertEqual(changes, {})

    def test_44_update_persists(self):
        """Test44 update saves the limits and applies them when stopped."""
        self.local.get_container_id.return_value = "ct1"
        self.local.cd_container.return_value = "/tmp/ct1"
        cmdp = CmdParser()
        cmdp.parse(["udocker", "update", "--memory=64m", "ct1"])
        udoc = UdockerCLI(self.local)
        with patch("udocker.cli.supervisor.is_running",
                   return_value=False), \
                patch("udocker.cli.supervisor.write_update") as write:
            self.assertEqual(udoc.do_update(cmdp), 0)
        write.assert_called_once_with("/tmp/ct1", {"memory": 67108864})

        cmdp = CmdParser()
        cmdp.parse(["udocker", "update", "ct1", "-c=512"])
        with patch("udocker.cli.supervisor.is_running",
                   return_value=False), \
                patch("udocker.cli.supervisor.write_update") as write:
            self.assertEqual(udoc.do_update(cmdp), 0)
        write.assert_called_once_with("/tmp/ct1", {"cpu_shares": 512})

        cmdp = CmdParser()
        cmdp.parse(["udocker", "update", "--memory=1g", "ct1"])
        with patch("udocker.cli.supervisor.is_running",
                   return_value=False), \
                patch.object(UdockerCLI, "_apply_updates_live",
                             return_value=(["boom"], [], set())), \
                patch("udocker.cli.supervisor.write_update") as write:
            self.assertEqual(udoc.do_update(cmdp), 1)
        self.assertFalse(write.called)

    def test_45_update_limits_merge(self):
        """Test45 saved updates override the saved monitor argv."""
        opt = {"memory": "1g", "restart": "always"}
        updates = {"memory": 64 * 1024 ** 2, "cpus": 0.5}
        with patch("udocker.cli.supervisor.read_update",
                   return_value=updates):
            UdockerCLI._apply_update_limits(opt, "/tmp/ct1")
        self.assertEqual(opt["memory"], 64 * 1024 ** 2)
        self.assertEqual(opt["cpus"], 0.5)
        self.assertEqual(opt["restart"], "always")

    def test_46_update_live_warnings(self):
        """Test46 live updates warn when a limit needs a restart."""
        tree = [12345]
        calls = []

        def fake_prlimit(pid, name, soft=None):
            """Record the calls and report a tight hard limit"""
            calls.append((pid, name, soft))
            if name == "nproc":
                return (7, 7)
            return (10, 5)

        with patch("udocker.cli.ulimits_util.prlimit", fake_prlimit):
            self.assertEqual(len(UdockerCLI._prlimit_tree(
                tree, "as", 4096, "--memory")), 1)
            self.assertEqual(len(UdockerCLI._prlimit_pids(tree, 100)), 1)
        self.assertEqual(calls, [(12345, "as", None),
                                 (12345, "nproc", None)])
        self.assertEqual(
            UdockerCLI._cpus_live("/proc/nonexistent", 0.5),
            ["--cpus: the container was started without a CPU limit;"
             " it applies on the next start"])

    def test_47_update_live_runc(self):
        """Test47 Rn limits live in the OCI spec and need a restart."""
        with patch.object(UdockerCLI, "_is_runc_mode",
                          return_value=True), \
                patch("udocker.cli.supervisor.is_running",
                      return_value=True), \
                patch("udocker.cli.supervisor.read_state",
                      return_value={"pid": 1}):
            (errors, notes, applied) = UdockerCLI(
                self.local)._apply_updates_live(
                    "ct1", "/tmp/ct1", {"memory": 1024})
        self.assertEqual(errors, [])
        self.assertEqual(applied, {"memory"})
        self.assertEqual(len(notes), 1)
        self.assertIn("OCI", notes[0])

    def test_49_update_argv(self):
        """Test49 monitor replays carry the apply-update marker."""
        argv = ["run", "ct1"]
        self.assertEqual(UdockerCLI._update_argv(argv),
                         ["run", "--apply-update", "ct1"])
        marked = ["run", "--apply-update", "ct1"]
        self.assertEqual(UdockerCLI._update_argv(marked), marked)

        with patch("udocker.cli.supervisor.clear_update") as clear:
            UdockerCLI._reset_update_limits(
                {"cpuset": "", "memory": "64m", "restart": "always"},
                "/tmp/ct1")
        clear.assert_called_once_with("/tmp/ct1", ["memory", "restart"])
        with patch("udocker.cli.supervisor.clear_update") as clear:
            UdockerCLI._reset_update_limits({"cpuset": ""}, "/tmp/ct1")
        self.assertFalse(clear.called)

    def test_48_cpuset(self):
        """Test48 cpuset parsing and live affinity changes."""
        self.assertEqual(UdockerCLI._parse_cpuset("0-1,3"), {0, 1, 3})
        for value in ("", "x", "2-1", "%d" % (os.cpu_count() or 1)):
            with self.assertRaises(ValueError):
                UdockerCLI._parse_cpuset(value)

        saved = os.sched_getaffinity(0)
        first = sorted(saved)[0]
        try:
            self.assertEqual(
                UdockerCLI._cpuset_live([os.getpid()], str(first)), [])
            self.assertEqual(os.sched_getaffinity(0), {first})
        finally:
            os.sched_setaffinity(0, saved)


    @patch('udocker.cli.ExecutionMode')
    def test_50_apply_runtime(self, mock_execmode):
        """Test50 --runtime maps runc/nvidia/crun onto udocker"""
        udoc = UdockerCLI(self.local)
        exec_mode = mock_execmode.return_value
        exec_mode.get_mode.return_value = "P1"
        exec_mode.set_mode.return_value = True
        self.assertEqual(udoc._apply_runtime("runc", "cid"), "")
        exec_mode.set_mode.assert_called_once_with("R1")

        exec_mode.reset_mock()
        exec_mode.get_mode.return_value = "R2"
        self.assertEqual(udoc._apply_runtime("io.containerd.runc.v2", "cid"),
                         "")
        self.assertFalse(exec_mode.set_mode.called)

        self.assertIn("not available", udoc._apply_runtime("bogus", "cid"))
        self.assertIn("setuid", udoc._apply_runtime("crun", "cid"))
        self.assertIn("--location", udoc._apply_runtime("runc", ""))

        with patch('udocker.cli.NvidiaMode') as nvidia:
            nvidia.return_value.set_mode.return_value = True
            self.assertEqual(udoc._apply_runtime("nvidia", "cid"), "")
            nvidia.assert_called_once_with(self.local, "cid")
            nvidia.return_value.set_mode.return_value = False
            self.assertIn("not available",
                          udoc._apply_runtime("nvidia", "cid"))

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_50_do_start_attach(self, mock_msg, mock_dockerio):
        """Test50 start -a attaches from the start and returns the code"""
        mock_msg.level = 0
        self.local.get_container_id.return_value = "cid"
        self.local.cd_container.return_value = "container-dir"
        udoc = UdockerCLI(self.local)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "start", "-a", "mycont"])
        with patch('udocker.cli.supervisor.read_conf',
                   return_value={"argv": ["udocker", "run", "img"]}), \
                patch('udocker.cli.supervisor.read_state', return_value={}), \
                patch('udocker.cli.supervisor.clear_stopped'), \
                patch('udocker.cli.supervisor.spawn', return_value=True), \
                patch('udocker.cli.supervisor.attach',
                      return_value=7) as mock_attach, \
                patch.object(UdockerCLI, '_is_runc_mode', return_value=False), \
                patch('udocker.cli.os.remove', side_effect=OSError):
            status = udoc.do_start(cmdp)
        self.assertEqual(status, 7)
        options = mock_attach.call_args[1]
        self.assertEqual(options["offset"], 0)
        self.assertTrue(options["no_stdin"])
        self.assertIsNotNone(options["kill_func"])
        self.assertFalse([item for item in
                          mock_msg.return_value.out.call_args_list
                          if "cid" in str(item)])

    def test_51_apply_network(self):
        """Test51 --network validation for the rootless modes"""
        self.assertIn("R1-R3",
                      UdockerCLI._apply_network({"netmode": "none"}, "P1"))
        self.assertEqual(
            UdockerCLI._apply_network({"netmode": "none"}, "R1"), "")
        self.assertIn("conflicting", UdockerCLI._apply_network(
            {"netmode": "none", "portsmap": ["80:80"]}, "R1"))
        with patch('udocker.cli.Msg'):
            self.assertEqual(
                UdockerCLI._apply_network({"netmode": "bridge"}, "P1"), "")
        self.assertEqual(
            UdockerCLI._apply_network({"netmode": "host"}, "P1"), "")

    def test_52_apply_publish(self):
        """Test52 --publish validation: privileged ports, address, udp"""
        opt = {"portsmap": ["8080:8080", "8080:8080",
                            "127.0.0.1:9090:9090"]}
        self.assertEqual(UdockerCLI._apply_publish(opt, "R1"), "")
        self.assertEqual(opt["portsmap"],
                         ["8080:8080", "127.0.0.1:9090:9090"])
        self.assertIn("needs root",
                      UdockerCLI._normalize_publish("80:8080", "R1")[1])
        self.assertIn("needs root",
                      UdockerCLI._normalize_publish("80:8080", "P1")[1])
        self.assertIn("P1/P2",
                      UdockerCLI._normalize_publish("8080:80", "R1")[1])
        self.assertEqual(UdockerCLI._normalize_publish("8080:80", "P1"),
                         (["8080:80"], ""))
        self.assertIn("only tcp",
                      UdockerCLI._normalize_publish("8080:53/udp", "R1")[1])
        self.assertIn("PRoot",
                      UdockerCLI._normalize_publish("127.0.0.1:8080:80",
                                                    "P1")[1])
        self.assertIn("invalid ranges specified for container and host"
                      " Ports: 80 and 8000-8010",
                      UdockerCLI._normalize_publish("8000-8010:80", "R1")[1])
        with patch.object(UdockerCLI, '_free_tcp_port', return_value=49153):
            self.assertEqual(UdockerCLI._normalize_publish("80", "P1"),
                             (["49153:80"], ""))
            self.assertEqual(
                UdockerCLI._normalize_publish("127.0.0.1::8080", "R1"),
                (["127.0.0.1:49153:8080"], ""))
        self.assertEqual(_docker_ports(["8080:8080",
                                        "127.0.0.1:9090:9090/tcp"]),
                         "0.0.0.0:8080->8080/tcp, "
                         "127.0.0.1:9090->9090/tcp")

    def test_53_apply_shm_size(self):
        """Test53 --shm-size: OCI size in R, private /dev/shm otherwise"""
        opt = {"shmsize": "64m"}
        self.assertEqual(UdockerCLI._apply_shm_size(opt, "R1"), "")
        self.assertEqual(opt["shmsize"], 67108864)
        self.assertNotIn("tmpfs", opt)
        opt = {"shmsize": "64m"}
        self.assertEqual(UdockerCLI._apply_shm_size(opt, "P1"), "")
        self.assertEqual(opt["tmpfs"], ["/dev/shm:size=67108864"])
        opt = {"shmsize": "64m"}
        self.assertEqual(UdockerCLI._apply_shm_size(opt), "")
        self.assertEqual(opt["shmsize"], 67108864)
        self.assertNotIn("tmpfs", opt)
        opt = {"shmsize": "0"}
        self.assertEqual(UdockerCLI._apply_shm_size(opt, "P1"), "")
        self.assertEqual(opt["shmsize"], 0)
        self.assertIn("invalid --shm-size",
                      UdockerCLI._apply_shm_size({"shmsize": "abc"}, "P1"))
        with patch('udocker.cli.Msg') as mock_msg:
            opt = {"shmsize": "64m", "ipc": "host"}
            self.assertEqual(UdockerCLI._apply_shm_size(opt, "R1"), "")
        self.assertEqual(opt["shmsize"], 0)
        self.assertNotIn("tmpfs", opt)
        self.assertIn("ignored", str(mock_msg.return_value.out.call_args))

    def test_54_ulimit_hard_limit(self):
        """Test54 a hard limit the host does not allow is refused rootless"""
        import resource
        current = resource.getrlimit(resource.RLIMIT_MEMLOCK)[1]
        unlimited = (current < 0 or
                     current == getattr(resource, "RLIM_INFINITY", -1))
        error = UdockerCLI._apply_resource_limits(
            {"ulimit": ["memlock=-1:-1"]})
        if unlimited:
            self.assertEqual(error, "")
        else:
            self.assertIn("cannot be raised rootless", error)
            self.assertIn("memlock", error)


    def test_55_error_envelope(self):
        """Test55 docker-shaped error helpers"""
        from udocker.cli import docker_daemon_error, docker_flag_error
        from udocker.cli import docker_usage_error
        with patch('udocker.cli.Msg') as mock_msg:
            docker_usage_error("stop")
            self.assertEqual(
                mock_msg.return_value.err.call_args[0][0],
                "udocker: 'udocker stop' requires at least 1 argument\n\n"
                "Usage:  udocker stop [OPTIONS] CONTAINER [CONTAINER...]\n\n"
                "See 'udocker stop --help' for more information")
            docker_flag_error("ps", "--bogus")
            self.assertEqual(
                mock_msg.return_value.err.call_args[0][0],
                "unknown flag: --bogus\n\nUsage:  udocker ps [OPTIONS]\n\n"
                "Run 'udocker ps --help' for more information")
            docker_flag_error("", "--bogus", global_option=True)
            self.assertIn("Usage:  udocker [OPTIONS] COMMAND",
                          mock_msg.return_value.err.call_args[0][0])
            docker_daemon_error("No such container: x")
            self.assertEqual(mock_msg.return_value.err.call_args[0][0],
                             "Error response from daemon: "
                             "No such container: x")

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_56_resolve_container(self, mock_msg, mock_dockerio):
        """Test56 a missing container is the daemon's answer, args are usage"""
        self.local.get_container_id.return_value = None
        udoc = UdockerCLI(self.local)
        self.assertFalse(udoc._resolve_container("nope", "stop"))
        self.assertEqual(mock_msg.return_value.err.call_args[0][0],
                         "Error response from daemon: "
                         "No such container: nope")
        self.assertEqual(udoc._resolve_container(None, "stop"), "")
        text = mock_msg.return_value.err.call_args[0][0]
        self.assertIn("'udocker stop' requires at least 1 argument", text)
        self.assertIn("See 'udocker stop --help'", text)

    def test_57_familiar_name(self):
        """Test57 familiar image names like docker reference.FamiliarString"""
        self.assertEqual(UdockerCLI._familiar_name("busybox", "latest"),
                         "busybox:latest")
        self.assertEqual(
            UdockerCLI._familiar_name("docker.io/library/busybox", "latest"),
            "busybox:latest")
        self.assertEqual(
            UdockerCLI._familiar_name("docker.io/library/busybox:tag"),
            "busybox:tag")
        self.assertEqual(UdockerCLI._familiar_name("localhost:5000/x", "1"),
                         "localhost:5000/x:1")

    @patch('udocker.cli.DockerIoAPI')
    @patch('udocker.cli.Msg')
    def test_58_inspect_missing(self, mock_msg, mock_dockerio):
        """Test58 inspect prints the empty array, then docker's error"""
        udoc = UdockerCLI(self.local)
        cmdp = CmdParser()
        cmdp.parse(["udocker", "inspect", "nope"])
        with patch.object(UdockerCLI, '_inspect_one', return_value=None):
            status = udoc.do_inspect(cmdp)
        self.assertEqual(status, 1)
        self.assertEqual(mock_msg.return_value.out.call_args[0][0], "[]")
        self.assertEqual(mock_msg.return_value.err.call_args[0][0],
                         "Error: No such object: nope")


if __name__ == '__main__':
    main()

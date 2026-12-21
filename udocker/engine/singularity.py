# -*- coding: utf-8 -*-
"""Singularity execution engine"""

import sys
import os

from udocker.engine.base import ExecutionEngineCommon
from udocker.msg import Msg
from udocker.config import Config
from udocker.helper.nixauth import NixAuthentication
from udocker.helper.unique import Unique
from udocker.helper.hostinfo import HostInfo
from udocker.utils.fileutil import FileUtil
from udocker.utils.uvolume import Uvolume
from udocker.utils.filebind import FileBind


class SingularityEngine(ExecutionEngineCommon):
    """Docker container execution engine using singularity
    Provides a namespaces based user space container.
    Inherits from ContainerEngine class
    """

    def __init__(self, localrepo, exec_mode):
        super(SingularityEngine, self).__init__(localrepo, exec_mode)
        self.executable = None                   # singularity
        self.execution_id = None

    def select_singularity(self):
        """Set singularity executable and related variables"""
        self.executable = Config.conf['use_singularity_executable']
        if not self.executable:
            self.executable = FileUtil("apptainer").find_exec()
        if not self.executable:
            self.executable = FileUtil("singularity").find_exec()

        if self.executable == "UDOCKER" or not self.executable:
            self.executable = ""
            arch = HostInfo().arch()
            image_list = ["apptainer-%s" % (arch), "apptainer",
                          "singularity-%s" % (arch), "singularity"]

            f_util = FileUtil(self.localrepo.bindir)
            self.executable = f_util.find_file_in_dir(image_list)

        if not os.path.exists(self.executable):
            Msg().err("Error: apptainer or singularity executable not found")
            Msg().out("Info: Host might not be supported this execution mode",
                      "specify path to\n      apptainer/singularity with",
                      "environment UDOCKER_USE_SINGULARITY_EXECUTABLE",
                      "\n      or choose other execution mode with: udocker",
                      "setup --execmode=<mode>", l=Msg.INF)
            sys.exit(1)

    def _get_volume_bindings(self):
        """Get the volume bindings string for singularity exec"""
        vol_list = []
        home_dir = NixAuthentication().get_home()
        home_is_binded = False
        tmp_is_binded = False
        vartmp_is_binded = False
        for vol in self.opt["vol"]:
            (host_path, cont_path) = Uvolume(vol).split()
            if os.path.isdir(host_path):
                if host_path == home_dir and cont_path in ("", host_path):
                    home_is_binded = True
                elif host_path == "/tmp" and cont_path in ("", "/tmp"):
                    tmp_is_binded = True
                elif host_path == "/var/tmp" and cont_path in ("", "/var/tmp"):
                    vartmp_is_binded = True
            vol_list.extend(["-B", "%s:%s" % (host_path, cont_path), ])
        if not home_is_binded:
            vol_list.extend(["--home", "%s/root:%s" % (self.container_root, "/root"), ])
        if not tmp_is_binded:
            vol_list.extend(["-B", "%s/tmp:/tmp" % (self.container_root), ])
        if not vartmp_is_binded:
            vol_list.extend(["-B", "%s/var/tmp:/var/tmp" % (self.container_root), ])
        return vol_list

    def _singularity_env_get(self):
        """Build environment string with user specified environment in
        the form SINGULARITYENV_var=value
        """
        singularityenv = {}
        for (key, val) in self.opt["env"]:
            singularityenv["SINGULARITYENV_%s" % key] = val
        return singularityenv

    def _singularity_debug(self):
        """Verbosity options passed to the singularity executable"""
        if Msg.level >= Msg.DBG:
            return ["--debug", "-v"]
        if self._has_option("--silent"):
            return ["--silent"]
        if self._has_option("--quiet"):
            return ["--quiet"]
        return []

    def _make_container_directories(self):
        """Create directories expected by Singularity"""
        FileUtil(self.container_root + "/var/tmp").mkdir()
        FileUtil(self.container_root + "/tmp").mkdir()
        FileUtil(self.container_root + "/proc").mkdir()
        FileUtil(self.container_root + "/dev").mkdir()
        FileUtil(self.container_root + "/sys").mkdir()
        FileUtil(self.container_root + "/root").mkdir()

    def _run_invalid_options(self):
        """Port publishing is handled by PRoot (P modes) or by the
        userspace TCP forwarder started by the CLI (F/R/S modes);
        there is nothing to reject here.
        """
        return

    def _run_as_root(self):
        """Set configure running as normal user or as root via --fakeroot
        """
        username = HostInfo().username()
        if "user" in self.opt:
            if self.opt["user"] == username:
                return False

            if self.opt["user"] != "root" and self.opt["uid"] != '0':
                Msg().out("Warning: running as another user not supported")
                return False

            if self._has_option("--fakeroot", "exec"):
                if (NixAuthentication().user_in_subuid(username) and
                        NixAuthentication().user_in_subgid(username)):
                    Config.conf['singularity_options'].extend(["--fakeroot", ])
                    return True

        self.opt["user"] = username
        return False

    def run(self, container_id):
        """Execute a Docker container using singularity.
        This is the main method invoked to run a container with singularity.
          * argument: container_id or name
          * options:  many via self.opt see the help
        """

        if os.path.isdir(FileBind(self.localrepo, container_id).container_orig_dir):
            FileBind(self.localrepo, container_id).restore()    # legacy 1.1.3

        Config.conf['sysdirs_list'] = (
            "/etc/resolv.conf", "/etc/host.conf",
            "/lib/modules",
        )

        # setup execution
        exec_path = self._run_init(container_id)
        if not exec_path:
            return 2

        self._check_arch()

        self.opt["cmd"][0] = exec_path.replace(self.container_root + "/", "")
        self._run_invalid_options()
        self._make_container_directories()
        self.select_singularity()
        self._run_as_root()

        # set environment variables
        self._run_env_set()
        singularity_debug = self._singularity_debug()

        if self.executable.startswith(self.localrepo.bindir):
            Config.conf['singularity_options'].extend(["-u", ])

        # if FileUtil("nvidia-smi").find_exec():
        #    Config.conf['singularity_options'].extend(["--nv", ])

        singularity_vol_list = self._get_volume_bindings()

        # build the actual command
        self.execution_id = Unique().uuid(self.container_id)
        cmd_l = self._set_cpu_affinity()
        cmd_l.append(self.executable)
        cmd_l.extend(singularity_debug)
        cmd_l.append("exec")
        cmd_l.extend(Config.conf['singularity_options'])
        if self.opt["cwd"]:
            cmd_l.extend(["--pwd", self.opt["cwd"], ])
        cmd_l.extend(singularity_vol_list)
        cmd_l.append(self.container_root)
        cmd_l.extend(self.opt["cmd"])
        Msg().out("CMD =", cmd_l, l=Msg.VER)

        # if not --hostenv clean the environment
        self._run_env_cleanup_dict()

        # execute
        os.environ.update(self._singularity_env_get())
        self._run_banner(self.opt["cmd"][0], '/')
        return self._exec_command(cmd_l)

    def exec_command(self, container_id, command, cwd="", env_vars=None,
                     capture=False):
        """Run a command in the container without starting an init process"""
        saved_environ = dict(os.environ)
        try:
            self.opt["cmd"] = list(command)
            if not self._run_init(container_id):
                return 2
            if cwd:
                self.opt["cwd"] = cwd
            for item in env_vars or []:
                self.opt["env"].append(item)
            self._make_container_directories()
            self.select_singularity()
            cmd_l = self._set_cpu_affinity()
            cmd_l.append(self.executable)
            cmd_l.extend(self._singularity_debug())
            cmd_l.append("exec")
            cmd_l.extend(Config.conf['singularity_options'])
            if self.opt["cwd"]:
                cmd_l.extend(["--pwd", self.opt["cwd"], ])
            cmd_l.extend(self._get_volume_bindings())
            cmd_l.append(self.container_root)
            cmd_l.extend(self.opt["cmd"])
            Msg().out("CMD =", cmd_l, l=Msg.VER)
            os.environ.update(self._singularity_env_get())
            return self._exec_command(cmd_l, capture=capture)
        finally:
            os.environ.clear()
            os.environ.update(saved_environ)

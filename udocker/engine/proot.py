# -*- coding: utf-8 -*-
"""PRoot execution engine"""

import sys
import os

from udocker.msg import Msg
from udocker.config import Config
from udocker.engine.base import ExecutionEngineCommon
from udocker.helper.hostinfo import HostInfo
from udocker.utils.uprocess import Uprocess
from udocker.utils.fileutil import FileUtil
from udocker.utils.uvolume import Uvolume


class PRootEngine(ExecutionEngineCommon):
    """Docker container execution engine using PRoot
    Provides a chroot like environment to run containers.
    Uses PRoot both as chroot alternative and as emulator of
    the root identity and privileges.
    Inherits from ContainerEngine class
    """

    def __init__(self, localrepo, exec_mode):
        super(PRootEngine, self).__init__(localrepo, exec_mode)
        self.executable = None                   # PRoot
        self.proot_noseccomp = False             # No seccomp mode
        self.proot_newseccomp = False            # New seccomp mode
        self._kernel = HostInfo().oskernel()     # Emulate kernel

    def select_proot(self):
        """Set proot executable and related variables"""
        self.executable = Config.conf['use_proot_executable']
        if not self.executable:
            self.executable = FileUtil("proot").find_exec()

        arch = HostInfo().arch()
        if self.executable == "UDOCKER" or not self.executable:
            self.executable = ""
            if HostInfo().oskernel_isgreater([4, 8, 0]):
                image_list = ["proot-%s-4_8_0" % (arch), "proot-%s" % (arch), "proot"]
            else:
                image_list = ["proot-%s" % (arch), "proot"]
            f_util = FileUtil(self.localrepo.bindir)
            self.executable = f_util.find_file_in_dir(image_list)

        if not os.path.exists(self.executable):
            Msg().err("Error: proot executable not found")
            Msg().out("Info: Host architecture might not be supported by",
                      "this execution mode:", arch,
                      "\n      specify path to proot with environment",
                      "UDOCKER_USE_PROOT_EXECUTABLE",
                      "\n      or choose other execution mode with: udocker",
                      "setup --execmode=<mode>", l=Msg.INF)
            sys.exit(1)

        if Config.conf['proot_noseccomp'] is not None:
            self.proot_noseccomp = Config.conf['proot_noseccomp']
        if self.exec_mode.get_mode() == "P2":
            self.proot_noseccomp = True
        if self._is_seccomp_patched(self.executable):
            self.proot_newseccomp = True

    def _is_seccomp_patched(self, executable):
        """Check if kernel has ptrace/seccomp fixes added
           on 4.8.0.
           Only required for kernels below 4.8.0 to check
           if the patch has been backported e.g CentOS 7
        """
        if "PROOT_NEW_SECCOMP" in os.environ:
            return True
        if ("PROOT_NO_SECCOMP" in os.environ or
                self.proot_noseccomp or
                HostInfo().oskernel_isgreater([4, 8, 0])):
            return False

        host_file = self.container_dir + "/osenv.json"
        host_info = self._get_saved_osenv(host_file)
        if host_info:
            if "PROOT_NEW_SECCOMP" in host_info:
                return True
            return False
        out = Uprocess().get_output([executable, "-r", "/",
                                     executable, "--help"])
        if not out:
            os.environ["PROOT_NEW_SECCOMP"] = "1"
            out = Uprocess().get_output([executable, "-r", "/",
                                         executable, "--help"])
            del os.environ["PROOT_NEW_SECCOMP"]
            if out:
                self._save_osenv(host_file, dict([("PROOT_NEW_SECCOMP", 1), ]))
                return True
        self._save_osenv(host_file)
        return False

    def _set_uid_map(self):
        """Set the uid_map string for container run command"""
        if self.opt["uid"] == "0":
            uid_map_list = ["-0", ]
        else:
            uid_map_list = \
                ["-i", self.opt["uid"] + ":" + self.opt["gid"], ]
        return uid_map_list

    def _create_mountpoint(self, host_path, cont_path, dirs_only=False):
        """Override create mountpoint"""
        return True

    def _get_volume_bindings(self):
        """Get the volume bindings string for container run command"""
        proot_vol_list = []
        for vol in self.opt["vol"]:
            uvolume = Uvolume(vol)
            (host_path, cont_path) = uvolume.split()
            if uvolume.readonly:
                Msg().out("Warning: read-only bind mounted read-write"
                          " (proot cannot enforce ro):", vol, l=Msg.WAR)
            proot_vol_list.extend(["-b", "%s:%s" % (host_path, cont_path)])
        return proot_vol_list

    def _get_network_map(self):
        """Get mapping of TCP/IP ports"""
        proot_netmap_list = []
        for (cont_port, host_port) in list(self._get_portsmap().items()):
            proot_netmap_list.extend(["-p", "%d:%d" % (cont_port, host_port)])
        if self.opt["netcoop"] and self._has_option("--netcoop"):
            proot_netmap_list.extend(["-n", ])
        if proot_netmap_list and self._has_option("--port"):
            return proot_netmap_list
        return []

    def _get_qemu_string(self):
        """Get the qemu string for container run command if emulation needed"""
        qemu_filename = self._get_qemu()
        return ["-q", qemu_filename] if qemu_filename else []

    def _build_command_line(self):
        """Build the PRoot command line for self.opt["cmd"]"""
        self.select_proot()

        # seccomp and ptrace behavior change on 4.8.0 onwards
        if self.proot_noseccomp or os.getenv("PROOT_NO_SECCOMP"):
            self.opt["env"].append("PROOT_NO_SECCOMP=1")

        if self.proot_newseccomp or os.getenv("PROOT_NEW_SECCOMP"):
            self.opt["env"].append("PROOT_NEW_SECCOMP=1")

        if not HostInfo().oskernel_isgreater([3, 0, 0]):
            self._kernel = "6.0.0"

        if self.opt["kernel"]:
            self._kernel = self.opt["kernel"]

        # set environment variables
        self._run_env_set()

        if Msg.level >= Msg.DBG:
            proot_verbose = ["-v", "9", ]
        else:
            proot_verbose = []

        if (Config.conf['proot_link2symlink'] and
                self._has_option("--link2symlink")):
            proot_link2symlink = ["--link2symlink", ]
        else:
            proot_link2symlink = []

        if (Config.conf['proot_killonexit'] and
                self._has_option("--kill-on-exit")):
            proot_kill_on_exit = ["--kill-on-exit", ]
        else:
            proot_kill_on_exit = []

        # build the actual command
        cmd_l = self._set_cpu_affinity()
        cmd_l.append(self.executable)
        cmd_l.extend(proot_verbose)
        cmd_l.extend(proot_kill_on_exit)
        cmd_l.extend(proot_link2symlink)
        cmd_l.extend(self._get_qemu_string())
        cmd_l.extend(self._get_volume_bindings())
        cmd_l.extend(self._set_uid_map())
        cmd_l.extend(["-k", self._kernel, ])
        cmd_l.extend(self._get_network_map())
        cmd_l.extend(["-r", self.container_root, ])

        if self.opt["cwd"]:  # set current working directory
            cmd_l.extend(["-w", self.opt["cwd"], ])
        cmd_l.extend(self.opt["cmd"])
        return cmd_l

    def _prepare_environment(self):
        """Clean the host environment and set PROOT_TMP_DIR"""
        self._run_env_cleanup_dict()
        # proot needs a tmp dir that it can canonicalize; the host TMPDIR
        # is dropped by the environment cleanup and may not be usable
        if not os.environ.get("PROOT_TMP_DIR"):
            os.environ["PROOT_TMP_DIR"] = Config.conf['tmpdir']
        os.environ.update(self.opt["env"].dict())

    def run(self, container_id):
        """Execute a Docker container using PRoot. This is the main method
        invoked to run the a container with PRoot.
          * argument: container_id or name
          * options:  many via self.opt see the help
        """

        # setup execution
        if not self._run_init(container_id):
            return 2

        cmd_l = self._build_command_line()
        Msg().out("CMD =", cmd_l, l=Msg.VER)
        self._prepare_environment()
        self._run_banner(self.opt["cmd"][0])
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
            cmd_l = self._build_command_line()
            Msg().out("CMD =", cmd_l, l=Msg.VER)
            self._prepare_environment()
            return self._exec_command(cmd_l, capture=capture)
        finally:
            os.environ.clear()
            os.environ.update(saved_environ)

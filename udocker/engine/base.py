# -*- coding: utf-8 -*-
"""Superclass for the execution engines"""

import os
import sys
import re
import hashlib
import ctypes
import json
import fcntl
import select
import struct
import termios
import tty
import subprocess

from udocker.genstr import is_genstr
from udocker.msg import Msg
from udocker.config import Config
from udocker.selfexec import readonly_argv
from udocker.engine.nvidia import NvidiaMode
from udocker.helper.nixauth import NixAuthentication
from udocker.helper.hostinfo import HostInfo
from udocker.helper.osinfo import OSInfo
from udocker.container.structure import ContainerStructure
from udocker.utils.filebind import FileBind
from udocker.utils.portforward import parse_port_spec
from udocker.utils.mountpoint import MountPoint
from udocker.utils.fileutil import FileUtil
from udocker.utils import uenv as uenv_module
from udocker.utils.uenv import Uenv
from udocker.utils.uvolume import Uvolume


# Runs the engine in a private user and mount namespace with the container
# root filesystem bind mounted read-only. This is how --read-only is enforced
# in the P and F modes, which have no mount namespace of their own.
_READONLY_WRAPPER = r'''
import ctypes
import os
import sys

root = sys.argv[1]
command = sys.argv[2:]
libc = ctypes.CDLL(None, use_errno=True)
CLONE_NEWUSER, CLONE_NEWNS = 0x10000000, 0x00020000
MS_BIND, MS_REMOUNT, MS_RDONLY = 4096, 32, 1
AT_FDCWD, AT_RECURSIVE = -100, 0x8000
MOUNT_SETATTR, ENOSYS = 442, 38


class MountAttr(ctypes.Structure):
    _fields_ = [("attr_set", ctypes.c_ulonglong),
                ("attr_clr", ctypes.c_ulonglong),
                ("propagation", ctypes.c_ulonglong),
                ("userns_fd", ctypes.c_ulonglong)]


def fail(message):
    sys.stderr.write("Error: --read-only: %s\n" % message)
    os._exit(1)


def mount_read_only():
    if libc.mount(root.encode(), root.encode(), b"none", MS_BIND, None):
        fail("cannot bind the container root filesystem")
    attr = MountAttr(1, 0, 0, 0)          # MOUNT_ATTR_RDONLY
    if libc.syscall(MOUNT_SETATTR, AT_FDCWD, root.encode(), AT_RECURSIVE,
                    ctypes.byref(attr), ctypes.sizeof(attr)) == 0:
        return
    if ctypes.get_errno() != ENOSYS or \
            libc.mount(b"none", root.encode(), b"none",
                       MS_REMOUNT | MS_BIND | MS_RDONLY, None):
        fail("cannot make the container root filesystem read-only")


ready_r, ready_w = os.pipe()
map_r, map_w = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(ready_r)
    os.close(map_w)
    libc.prctl(4, 1, 0, 0, 0)
    if libc.unshare(CLONE_NEWUSER):
        fail("user namespaces are not available")
    libc.prctl(4, 1, 0, 0, 0)
    os.write(ready_w, b"x")
    os.close(ready_w)
    if os.read(map_r, 1) != b"y":
        os._exit(1)
    os.close(map_r)
    if os.getuid() != 0:
        fail("cannot map the user namespace")
    if libc.unshare(CLONE_NEWNS):
        fail("mount namespaces are not available")
    mount_read_only()
    try:
        os.execvpe(command[0], command, os.environ)
    except OSError as error:
        sys.stderr.write("Error: cannot execute the container engine: %s\n"
                         % error)
        os._exit(127)
os.close(ready_w)
os.close(map_r)
if os.read(ready_r, 1) != b"x":
    os._exit(1)
os.close(ready_r)
for (path, data) in (("/proc/%d/uid_map" % pid, "0 %d 1\n" % os.getuid()),
                     ("/proc/%d/setgroups" % pid, "deny"),
                     ("/proc/%d/gid_map" % pid, "0 %d 1\n" % os.getgid())):
    try:
        with open(path, "w") as handle:
            handle.write(data)
    except OSError:
        pass
os.write(map_w, b"y")
os.close(map_w)
while True:
    try:
        (_, status) = os.waitpid(pid, 0)
        break
    except InterruptedError:
        continue
if os.WIFSIGNALED(status):
    os._exit(128 + os.WTERMSIG(status))
os._exit(os.WEXITSTATUS(status))
'''


class ExecutionEngineCommon(object):
    """Docker container execution engine parent class
    Provides the container execution methods that are common to
    the execution drivers.
    """

    # Metadata defaults
    opt = {}                     # Run options
    opt["nometa"] = False            # Don't load metadata
    opt["nosysdirs"] = False         # Bind host dirs
    opt["dri"] = False               # Directories needed for DRI
    opt["bindhome"] = False          # Bind user home dir
    opt["hostenv"] = False           # Pass host env
    opt["hostauth"] = False          # Use hostauth_list
    opt["containerauth"] = False     # Authentication from container
    opt["novol"] = []                # Volume bindings to ignore
    opt["env"] = Uenv()              # Environment from container
    opt["envfile"] = []              # File with environment variables
    opt["vol"] = []                  # Volumes to mount
    opt["tmpfs"] = []                # Ephemeral writable directories
    opt["shmsize"] = 0               # /dev/shm size in bytes (0 = default)
    opt["readonly"] = False          # Read-only root filesystem
    opt["nonewprivs"] = False        # No-new-privileges process flag
    opt["capdrop"] = []              # Capabilities dropped in R modes
    opt["cpuset"] = ""               # Container CPU affinity
    opt["user"] = ""                 # User to run in the container
    opt["uid"] = ""                  # Numeric uid of opt["user"]
    opt["gid"] = ""                  # Numeric gid of opt["user"]
    opt["gecos"] = ""                # Account gecos field
    opt["home"] = ""                 # Account home directory
    opt["shell"] = ""                # Account login shell
    opt["cwd"] = ""                  # Default dir in the container
    opt["entryp"] = ""               # Container entrypoint
    opt["cmd"] = []                  # Command to execute
    opt["hostname"] = ""             # Hostname TBD
    opt["domain"] = ""               # Host domainname TBD
    opt["volfrom"] = []              # Mount vol from container TBD
    opt["portsmap"] = []             # Ports mapped in container
    opt["devices"] = []              # Devices passed to container
    opt["nobanner"] = True           # Printing of startup banner (opt-in)
    opt["dns"] = []                  # DNS servers for the container
    opt["dnssearch"] = []            # DNS search domains
    opt["tty"] = False               # Allocate a pseudo terminal
    opt["interactive"] = False       # Keep stdin attached (non tty stdin)
    opt["addhost"] = []              # Extra /etc/hosts entries
    opt["labels"] = []               # Container labels
    opt["ulimit"] = []               # Resource limits
    opt["netmode"] = ""              # --network: none keeps a private netns
    opt["stopsignal"] = ""           # Signal used by stop
    opt["stoptimeout"] = None        # Seconds stop waits before KILL

    def __init__(self, localrepo, exec_mode):
        self.localrepo = localrepo            # LocalRepository instance
        self.opt = dict(ExecutionEngineCommon.opt)
        for key in ("vol", "tmpfs", "volfrom", "envfile", "portsmap",
                    "devices", "dns", "dnssearch", "addhost",
                    "labels", "ulimit", "novol"):
            if isinstance(self.opt.get(key), list):
                self.opt[key] = list(self.opt[key])
        if isinstance(self.opt.get("env"), uenv_module.Uenv):
            self.opt["env"] = uenv_module.Uenv(
                {name: item for (name, item) in self.opt["env"]})
        self.container_id = ""                # Container id
        self.container_dir = ""               # Container directory
        self.container_root = ""              # ROOT of container filesystem
        self.container_names = []             # Container names
        self.imagerepo = None                 # Imagerepo of container image
        self.hostauth_list = ()               # Authentication files to be used
        self.exec_mode = exec_mode            # ExecutionMode instance
        self.mountp = None                    # MountPoint object
        self.executable = ""                  # Executable proot, runc, etc
        self.exit_code = 0                    # Error code of the last run

    def _has_option(self, search_option, arg=None):
        """Check if executable has a given cli option"""
        return HostInfo().cmd_has_option(self.executable, search_option, arg)

    def _get_portsmap(self, by_container=True):
        """List of TCP/IP ports mapped indexed by container port"""
        indexed_portmap = {}
        for portmap in self.opt["portsmap"]:
            parsed = parse_port_spec(portmap)
            if not parsed or not parsed[1]:
                continue
            host_port = int(parsed[1])
            cont_port = int(parsed[2])
            if by_container:
                indexed_portmap[cont_port] = host_port
            else:
                indexed_portmap[host_port] = cont_port
        return indexed_portmap

    def _set_cpu_affinity(self):
        """Set the cpu affinity string for container run command"""
        # find set affinity executable
        if not self.opt["cpuset"]:
            return []
        exec_cmd = []
        for exec_cmd in Config.conf['cpu_affinity_exec_tools']:
            exec_name = \
                FileUtil(exec_cmd[0]).find_exec()
            if exec_name:
                exec_cmd[0] = exec_name
                for (index, arg) in enumerate(exec_cmd):
                    if arg == "%s":
                        exec_cmd[index] = self.opt["cpuset"]
                return exec_cmd
        self.opt["cpuset"] = ""
        return []

    def _create_mountpoint(self, host_path, cont_path, dirs_only=False):
        """Create mountpoint"""
        if dirs_only and not FileUtil(host_path).isdir():
            return True
        if self.mountp.create(host_path, cont_path):
            self.mountp.save(cont_path)
            return True
        return False

    def _anonymous_volume_name(self, spec):
        """Repository volume name of the anonymous volume of one binding.

        The name is derived from the container and the container path, so
        start, exec and healthchecks resolve the same volume as run.
        """
        seed = "%s:%s" % (self.container_id, spec)
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()

    def _resolve_named_volumes(self):
        """Replace named volumes with their host pathname.

        A volume source without a leading slash is a named volume, as in
        docker -v name:/path, and a binding that names only a container
        path is an anonymous volume, as in docker -v /path. Both are
        created when missing. The resolved host path is an ordinary
        directory inside the repository, so every execution mode mounts it
        as a plain bind mount.
        """
        for index in range(len(self.opt["vol"])):
            spec = self.opt["vol"][index]
            volume = Uvolume(spec)
            if volume.anonymous:
                container = volume.anonymous_spec()
                host_path = self._anonymous_volume_name(container)
                if not self.localrepo.create_volume(host_path):
                    Msg().err("Error: cannot create volume:", host_path)
                    return False
                self.opt["vol"][index] = "%s:%s" % (
                    self.localrepo.get_volume_path(host_path), container)
                continue
            (host_path, cont_path) = volume.split()
            if not host_path or host_path.startswith('/'):
                continue
            if not self.localrepo.create_volume(host_path):
                Msg().err("Error: invalid volume name:", host_path)
                return False
            self.opt["vol"][index] = "%s:%s" % (
                self.localrepo.get_volume_path(host_path), cont_path)
        return True

    def _check_volumes(self):
        """Check volume paths"""
        if not self._resolve_named_volumes():
            return False
        for vol in list(self.opt["vol"]):
            (host_path, cont_path) = Uvolume(vol).split()
            if not (host_path and host_path.startswith('/')):
                Msg().err("Error: invalid host volume path:", host_path)
                return False
            if not (cont_path and cont_path != '/' and
                    cont_path.startswith('/')):
                Msg().err("Error: invalid container volume path:", cont_path)
                return False
            if not os.path.exists(host_path):
                if (host_path in Config.conf['dri_list'] or
                        host_path in Config.conf['sysdirs_list']):
                    self.opt["vol"].remove(vol)
                    continue
                Msg().err("Error: invalid host volume path:", host_path)
                return False
            if not self._create_mountpoint(host_path, cont_path):
                Msg().err("Error: creating mountpoint:", host_path, cont_path)
                return False
        return True

    def _get_bindhome(self):
        """Binding of the host $HOME in to the container $HOME"""
        if self.opt["bindhome"]:
            return NixAuthentication().get_home()
        return ""

    def _is_volume(self, path):
        """Is path a host_path in the volumes list"""
        for vol in list(self.opt["vol"]):
            (host_path, cont_path) = Uvolume(vol).split()
            if host_path and host_path == Uvolume().cleanpath(path):
                return cont_path
        return ""

    def _is_mountpoint(self, path):
        """Is path a host_path in the volumes list"""
        for vol in list(self.opt["vol"]):
            (host_path, cont_path) = Uvolume(vol).split()
            if cont_path and cont_path == Uvolume().cleanpath(path):
                return host_path
        return ""

    @staticmethod
    def _host_bindings(paths):
        """Host paths that are mounted at the same path in the container

        The plain form would be read as an anonymous volume (docker -v
        /path), so the host and container paths are written explicitly.
        """
        return ["%s:%s" % (path, path) for path in paths]

    def _set_volume_bindings(self):
        """Set the volume bindings string for container run command"""
        # predefined volume bindings --sysdirs --hostauth --dri
        if not self.opt["nosysdirs"]:
            self.opt["vol"].extend(
                self._host_bindings(Config.conf['sysdirs_list']))
        if self.opt["hostauth"]:
            self.opt["vol"].extend(self.hostauth_list)
        if self.opt["dri"]:
            self.opt["vol"].extend(
                self._host_bindings(Config.conf['dri_list']))
        home = self._get_bindhome()
        if home:
            self.opt["vol"].append(home)
        # remove directory bindings specified with --novol
        for novolume in list(self.opt["novol"]):
            found = False
            for vol in list(self.opt["vol"]):
                if novolume in (vol, vol.split(':')[0]):
                    self.opt["vol"].remove(vol)
                    found = True
            if not found:
                Msg().err("Warning: --novol %s not in volumes list"
                          % novolume, l=Msg.WAR)
        if not self._setup_resolv_conf():
            return False
        if not self._setup_hosts():
            return False
        return self._check_volumes()

    def _setup_hosts(self):
        """Private /etc/hosts and /etc/hostname for --hostname/--add-host"""
        hostname = self.opt.get("hostname") or ""
        addhost = self.opt.get("addhost") or []
        if not (hostname or addhost):
            return True
        if hostname and ("/" in hostname or " " in hostname):
            Msg().err("Error: invalid hostname:", hostname)
            return False
        lines = ["127.0.0.1 localhost",
                 "::1 localhost ip6-localhost ip6-loopback"]
        if hostname:
            lines.append("127.0.1.1 %s" % hostname)
        for entry in addhost:
            text = str(entry)
            if ":" in text:
                (name, address) = text.split(":", 1)
            elif "=" in text:
                (name, address) = text.split("=", 1)
            else:
                name = address = ""
            if not (name and address):
                Msg().err("Error: --add-host expects host:ip:", text)
                return False
            lines.append("%s %s" % (address, name))
        tmp_file = FileUtil("hosts").mktmp()
        if not FileUtil(tmp_file).putdata("\n".join(lines) + "\n", "w"):
            Msg().err("Error: cannot create the container /etc/hosts")
            return False
        self.opt["vol"].append(tmp_file + ":/etc/hosts")
        if hostname:
            tmp_name = FileUtil("hostname").mktmp()
            if not FileUtil(tmp_name).putdata(hostname + "\n", "w"):
                Msg().err("Error: cannot create the container /etc/hostname")
                return False
            self.opt["vol"].append(tmp_name + ":/etc/hostname")
            if not self.opt["env"].getenv("HOSTNAME"):
                self.opt["env"].append("HOSTNAME=%s" % hostname)
        return True

    def _setup_resolv_conf(self):
        """Provide the container /etc/resolv.conf from --dns / --dns-search

        The host file is bind mounted by default via sysdirs; when the user
        supplies DNS settings a private resolv.conf is generated and takes
        the place of the host one.
        """
        if not (self.opt["dns"] or self.opt["dnssearch"]):
            return True
        lines = ["nameserver %s" % dns for dns in self.opt["dns"]]
        for search in self.opt["dnssearch"]:
            lines.append("search %s" % search)
        tmp_file = FileUtil("resolv.conf").mktmp()
        if not FileUtil(tmp_file).putdata("\n".join(lines) + "\n", "w"):
            Msg().err("Error: cannot create the container resolv.conf")
            return False
        cont_path = "/etc/resolv.conf"
        for vol in list(self.opt["vol"]):
            if Uvolume(vol).split() == ("/etc/resolv.conf", cont_path):
                self.opt["vol"].remove(vol)
        self.opt["vol"].append(tmp_file + ":" + cont_path)
        return True

    def _check_paths(self):
        """Make sure we have a reasonable default PATH and CWD"""
        if not self.opt["env"].getenv("PATH"):
            if self.opt["uid"] == "0":
                path = Config.conf['root_path']
            else:
                path = Config.conf['user_path']
            self.opt["env"].append("PATH=%s" % path)
        # verify if the working directory is valid and fix it
        if not self.opt["cwd"]:
            self.opt["cwd"] = self.opt["home"]
        cwd_path = FileUtil(self.container_root).cont2host(self.opt["cwd"],
                                                           self.opt["vol"])
        if os.path.isdir(cwd_path):
            return True
        Msg().err("Error: invalid working directory: ", self.opt["cwd"])
        return False

    def _check_executable(self):
        """Check if executable exists and has execute permissions"""
        if self.opt["entryp"] and is_genstr(self.opt["entryp"]):
            self.opt["entryp"] = self.opt["entryp"].strip().split(' ')
        if isinstance(self.opt["entryp"], list):
            if self.opt["cmd"]:                                     # and cmd
                cmd_args = self.opt["cmd"]
                self.opt["cmd"] = self.opt["entryp"]
                self.opt["cmd"].extend(cmd_args)   # cmd=args entryp
            else:
                self.opt["cmd"] = self.opt["entryp"]
        if not self.opt["cmd"]:
            self.opt["cmd"] = Config.conf['cmd']
            Msg().err("Warning: no command assuming:", self.opt["cmd"],
                      l=Msg.WAR)
        exec_name = self.opt["cmd"][0]            # exec pathname without args
        if exec_name.startswith("./") or exec_name.startswith("../"):
            exec_name = self.opt["cwd"] + '/' + exec_name

        path = self.opt["env"].getenv("PATH")
        # DEBUG
        requested = exec_name
        exec_name = FileUtil(exec_name).find_exec(path, self.container_root,
                                                  self.opt["vol"],
                                                  self.opt["cwd"])
        if exec_name:
            return self.container_root + '/' + exec_name
        self.exit_code = 126 if self._command_exists(requested) else 127
        Msg().err("Error: command not found or has no execute bit set: ",
                  self.opt["cmd"])
        return ""

    def _command_exists(self, exec_name):
        """Is the command present in the container without the exec bit"""
        if not isinstance(exec_name, str) or not exec_name:
            return False
        if "/" in exec_name:
            if not exec_name.startswith("/"):
                exec_name = (self.opt["cwd"] or "/").rstrip("/") + "/" + \
                    exec_name
            return os.path.exists(self.container_root + exec_name)
        path = self.opt["env"].getenv("PATH") or Config.conf['root_path']
        for directory in path.split(":"):
            if not directory:
                continue
            candidate = (self.container_root + "/" + directory.strip("/") +
                         "/" + exec_name)
            if os.path.exists(candidate):
                return True
        return False

    def _run_load_metadata(self, container_id):
        """Load container metadata from container JSON payload"""
        # get container metadata unless we are dealing with a simple directory
        # tree in which case we don't have metadata
        if Config.conf['location']:
            container_dir = ""
            container_json = []
        else:
            container_structure = \
                ContainerStructure(self.localrepo, container_id)
            (container_dir, container_json) = \
                container_structure.get_container_attr()
            if not container_dir:
                return (None, None)
            # load metadata from container
            if not self.opt["nometa"]:
                if not self.opt["user"]:
                    self.opt["user"] = \
                        container_structure.get_container_meta(
                            "User", "", container_json)
                if not self.opt["cwd"]:
                    self.opt["cwd"] = \
                        container_structure.get_container_meta(
                            "WorkingDir", "", container_json)
                if not self.opt["hostname"]:
                    self.opt["hostname"] = \
                        container_structure.get_container_meta(
                            "Hostname", "", container_json)
                if not self.opt["domain"]:
                    self.opt["domain"] = \
                        container_structure.get_container_meta(
                            "Domainname", "", container_json)
                if self.opt["entryp"] is False:
                    self.opt["entryp"] = \
                        container_structure.get_container_meta("Entrypoint", [], container_json)
                    if not self.opt["cmd"]:
                        self.opt["cmd"] = \
                            container_structure.get_container_meta("Cmd", [], container_json)
                elif not self.opt["entryp"]:
                    self.opt["entryp"] = []
                elif isinstance(self.opt["entryp"], str):
                    self.opt["entryp"] = self.opt["entryp"].strip().split(' ')

                self.opt["Volumes"] = \
                    container_structure.get_container_meta("Volumes", [], container_json)
                self.opt["env"].extendif(
                    container_structure.get_container_meta("Env", [], container_json))

        return (container_dir, container_json)

    def _select_auth_files(self):
        """Select authentication files to use /etc/passwd /etc/group"""
        cont_passwd = self.container_root + "/etc/passwd"
        cont_group = self.container_root + "/etc/group"
        bind_passwd = self.container_dir + FileBind.orig_dir + "/#etc#passwd"
        bind_group = self.container_dir + FileBind.orig_dir + "/#etc#group"
        #
        if os.path.islink(cont_passwd) and os.path.isfile(bind_passwd):
            passwd = bind_passwd
        else:
            passwd = cont_passwd
        if os.path.islink(cont_group) and os.path.isfile(bind_group):
            group = bind_group
        else:
            group = cont_group
        if self._is_mountpoint("/etc/passwd"):
            passwd = self._is_mountpoint("/etc/passwd")
        if self._is_mountpoint("/etc/group"):
            group = self._is_mountpoint("/etc/group")
        return (passwd, group)

    def _validate_user_str(self, user):
        """Parse string with uid:gid or username"""
        user_id = {}
        if not is_genstr(user):
            return user_id

        if re.match("^[a-zA-Z_][a-zA-Z0-9_.-]*$", user):
            user_id["user"] = user
            return user_id

        match = re.match("^(\\d+)(:(\\d+)){0,1}$", user)
        if match:
            user_id["uid"] = match.group(1)
            if match.group(3):
                user_id["gid"] = match.group(3)

        return user_id

    def _user_from_str(self, user, host_auth=None, container_auth=None):
        """user password entry from host or container passwd
           Returns (valid_user: bool, user_passwd_fields: dict)
        """
        user_id = self._validate_user_str(user)
        if not user_id:
            return (False, user_id)
        search_field = user_id.get("uid", user_id.get("user", ""))
        if self.opt["hostauth"]:
            (self.opt["user"], self.opt["uid"], self.opt["gid"],
             self.opt["gecos"], self.opt["home"], self.opt["shell"]) = \
                host_auth.get_user(search_field)
        else:
            (self.opt["user"], self.opt["uid"], self.opt["gid"],
             self.opt["gecos"], self.opt["home"], self.opt["shell"]) = \
                container_auth.get_user(search_field)
        return (True, user_id)

    def _setup_container_user(self, user):
        """Once we know which username to use inside the container
        we need to check if it exists in the passwd file that will
        be used inside the container. Since we can override the
        usage of the container /etc/passwd and /etc/group with
        files passed from the host, then we must check if this
        username is in the appropriate file so:
        1. check if the passwd will be the one of the host system
           either because we passwd --hostauth or because we did
           --volume=/etc/passwd:/etc/passwd
        2. else we are using the container original /etc/passwd
        In either case the user specified may not exist, in which
        case we copy the passwd file to a new file and we create
        the intended user. The file is then passwd/mapped into
        the container.
        """
        host_auth = NixAuthentication()
        (passwd, group) = self._select_auth_files()
        container_auth = NixAuthentication(passwd, group)
        if not user:
            user = "root"
        (valid_user, user_id) = self._user_from_str(user,
                                                    host_auth, container_auth)
        if not valid_user:
            Msg().err("Error: invalid syntax for user", user)
            return False
        if (self._is_mountpoint("/etc/passwd") or
                self._is_mountpoint("/etc/group")):
            self.opt["hostauth"] = self.opt["containerauth"] = False
            return True
        if self.opt["user"]:
            if self.opt["user"] != "root":
                self.opt["uid"] = str(HostInfo.uid)
                self.opt["gid"] = str(HostInfo.gid)
        else:
            if self.opt["hostauth"] or self.opt["containerauth"]:
                Msg().err("Error: user not found")
                return False
            self.opt["user"] = user_id["user"] if "user" in user_id else user
            self.opt["uid"] = user_id["uid"] if "uid" in user_id else ""
            self.opt["gid"] = user_id["gid"] if "gid" in user_id else ""
        self._create_user(container_auth, host_auth)
        return True

    def _setup_container_user_noroot(self, user):
        """ Setup user for engines without root support.
        Equivalent to _setup_container_user() for engines without root support.
        """
        host_auth = NixAuthentication()
        (passwd, group) = self._select_auth_files()
        container_auth = NixAuthentication(passwd, group)
        if not user:
            user = HostInfo().username()
        (valid_user, user_id) = self._user_from_str(user,
                                                    host_auth, container_auth)
        if not valid_user:
            Msg().err("Error: invalid syntax for user", user)
            return False
        if self.opt["user"] == "root":
            self.opt["user"] = HostInfo().username()
            self.opt["uid"] = str(HostInfo.uid)
            self.opt["gid"] = str(HostInfo.gid)
        if (self._is_mountpoint("/etc/passwd") or
                self._is_mountpoint("/etc/group")):
            self.opt["hostauth"] = self.opt["containerauth"] = False
            return True
        if self.opt["user"]:
            self.opt["uid"] = str(HostInfo.uid)
            self.opt["gid"] = str(HostInfo.gid)
        else:
            if self.opt["hostauth"] or self.opt["containerauth"]:
                Msg().err("Error: user not found on host")
                return False
            self.opt["user"] = user_id["user"] if "user" in user_id else user
            self.opt["uid"] = user_id["uid"] if "uid" in user_id else ""
            self.opt["gid"] = user_id["gid"] if "gid" in user_id else ""
        self._create_user(container_auth, host_auth)
        return True

    def _fill_user(self):
        """Fill in values for user to be used in the account creation.
        Provide default values in case the required fields are empty.
        """
        if not self.opt["uid"]:
            self.opt["uid"] = str(HostInfo.uid)
        if not self.opt["gid"]:
            self.opt["gid"] = str(HostInfo.gid)
        if not self.opt["user"]:
            self.opt["user"] = "udoc" + self.opt["uid"][0:4]
        if self.opt["bindhome"]:
            self.opt["home"] = NixAuthentication().get_home()
        if not self.opt["home"]:
            self.opt["home"] = '/'
        if not self.opt["shell"]:
            self.opt["shell"] = "/bin/sh"
        if not self.opt["gecos"]:
            self.opt["gecos"] = "*UDOCKER*"

    def _create_user(self, container_auth, host_auth):
        """If we need to create a new user then we first
        copy /etc/passwd and /etc/group to new files and them
        we add the user account into these copied files which
        later are binding/mapped/passed to the container. So
        setup this binding as well via hostauth.
        """
        if self.opt["containerauth"]:
            tmp_passwd = container_auth.passwd_file
            tmp_group = container_auth.group_file
            self.opt["hostauth"] = False
        else:
            FileUtil().umask(0o077)
            tmp_passwd = FileUtil("passwd").mktmp()
            tmp_group = FileUtil("group").mktmp()
            if self.opt["hostauth"]:
                FileUtil("/etc/passwd").copyto(tmp_passwd)
                FileUtil("/etc/group").copyto(tmp_group)
            else:
                FileUtil(container_auth.passwd_file).copyto(tmp_passwd)
                FileUtil(container_auth.group_file).copyto(tmp_group)
            FileUtil().umask()
        if not (self.opt["containerauth"] or self.opt["hostauth"]):
            Msg().out("Debug: non-existing user will be created", l=Msg.DBG)
            self._fill_user()
            new_auth = NixAuthentication(tmp_passwd, tmp_group)
            new_auth.add_user(self.opt["user"], 'x',
                              self.opt["uid"], self.opt["gid"],
                              self.opt["gecos"], self.opt["home"],
                              self.opt["shell"])
            (group, dum1, dum2) = host_auth.get_group(self.opt["gid"])
            if not group:
                new_auth.add_group(self.opt["user"], self.opt["gid"])
            for sup_gid in os.getgroups():
                new_auth.add_group('G' + str(sup_gid), str(sup_gid),
                                   [self.opt["user"], ])
        if not self.opt["containerauth"]:
            self.opt["hostauth"] = True
            self.hostauth_list = (tmp_passwd + ":/etc/passwd",
                                  tmp_group + ":/etc/group")
        return True

    def _run_banner(self, cmd, char="*"):
        """Print a container startup banner"""
        if not self.opt["nobanner"]:
            Msg().out("",
                      "\n", char * 78,
                      "\n", char, " " * 74, char,
                      "\n", char,
                      ("STARTING " + self.container_id).center(74, " "), char,
                      "\n", char, " " * 74, char,
                      "\n", char * 78, "\n",
                      "executing:", os.path.basename(cmd), l=Msg.INF)

    def _run_env_cleanup_dict(self):
        """Allow only to pass essential environment variables."""
        environ_copy = os.environ.copy()
        for env_var in environ_copy:
            if env_var in Config.conf['invalid_host_env']:
                del os.environ[env_var]
                continue
            if not self.opt["hostenv"]:
                if env_var not in Config.conf['valid_host_env']:
                    del os.environ[env_var]

    def _run_env_cleanup_list(self):
        """ Allow only to pass essential environment variables.
            Overriding parent ExecutionEngineCommon() class.
        """
        container_env = self.opt["env"].keys()
        for (env_var, value) in list(os.environ.items()):
            if not env_var:
                continue
            if (env_var in Config.conf['invalid_host_env'] or env_var in container_env):
                continue
            if ((not self.opt["hostenv"]) and env_var not in Config.conf['valid_host_env']):
                continue

            self.opt["env"].append("%s=%s" % (env_var, value))

    def _run_env_set(self):
        """Environment variables to set"""
        self.opt["env"].appendif("HOME=" + self.opt["home"])
        self.opt["env"].append("USER=" + self.opt["user"])
        self.opt["env"].append("LOGNAME=" + self.opt["user"])
        self.opt["env"].append("USERNAME=" + self.opt["user"])

        if str(self.opt["uid"]) == "0":
            self.opt["env"].append(r"PS1=%s# " % self.container_id[:8])
        else:
            self.opt["env"].append(r"PS1=%s\$ " % self.container_id[:8])

        self.opt["env"].append("SHLVL=0")
        self.opt["env"].append("container_ruser=" + HostInfo().username())
        self.opt["env"].append("container_root=" + self.container_root)
        self.opt["env"].append("container_uuid=" + self.container_id)
        self.opt["env"].append("container_execmode=" +
                               self.exec_mode.get_mode())
        cont_name = self.container_names
        # Add nvidia library path to LD_LIBRARY_PATH
        nvidia_mode = NvidiaMode(self.localrepo, self.container_id)
        if nvidia_mode.get_mode():
            nvidia_mode.merge_path_env(self.opt["env"])
        # if Python 3
        if sys.version_info[0] >= 3:
            names = str(cont_name).translate(str.maketrans('', '', " '\"[]"))
        else:
            names = str(cont_name).translate(None, " '\"[]")

        self.opt["env"].append("container_names=" + names)

    def _run_env_cmdoptions(self):
        """Load environment from file --env-file="""
        for envfile in self.opt["envfile"]:
            envdata = FileUtil(envfile).getdata('r')
            for line in envdata.split("\n"):
                self.opt["env"].appendif(line)

    def _run_init(self, container_id):
        """Prepare execution of the container
        To be called by the run() method of the actual ExecutionEngine
        """
        try:
            (container_dir, dummy) = \
                self._run_load_metadata(container_id)
        except (ValueError, TypeError):
            return ""

        if not (container_dir or Config.conf['location']):
            return ""

        self._run_env_cmdoptions()

        if Config.conf['location']:               # using specific root tree
            self.container_root = Config.conf['location']
        else:
            self.container_root = container_dir + "/ROOT"

        # container name(s) from container_id
        self.container_names = self.localrepo.get_container_name(container_id)
        self.container_id = container_id
        self.container_dir = container_dir

        # execution mode
        # self.exec_mode = ExecutionMode(self.localrepo, self.container_id)

        # which user to use inside the container and setup its account
        if not self._setup_container_user(self.opt["user"]):
            return ""

        # setup mountpoints
        self.mountp = MountPoint(self.localrepo, self.container_id)

        if not self._set_volume_bindings():
            return ""

        if not self._check_paths():
            return ""

        exec_path = self._check_executable()

        return exec_path

    def _get_saved_osenv(self, filename):
        """get saved osenv from json file"""
        try:
            return json.loads(FileUtil(filename).getdata())
        except (IOError, OSError, ValueError, TypeError):
            return {}

    def _is_same_osenv(self, filename):
        """Check if the host has changed"""
        saved = self._get_saved_osenv(filename)
        try:
            if (saved["osversion"] == HostInfo().osversion() and
                    saved["oskernel"] == HostInfo().oskernel() and
                    saved["arch"] == HostInfo().arch() and
                    saved["osdistribution"] == str(OSInfo("/").osdistribution())):
                return saved
        except (ValueError, TypeError, KeyError):
            pass
        return {}

    def _save_osenv(self, filename, save=None):
        """Save host info for is_same_host()"""
        if save is None:
            save = {}
        try:
            save["osversion"] = HostInfo().osversion()
            save["oskernel"] = HostInfo().oskernel()
            save["arch"] = HostInfo().arch()
            save["osdistribution"] = str(OSInfo("/").osdistribution())
            if FileUtil(filename).putdata(json.dumps(save)):
                return True
        except (ValueError, TypeError, IndexError, KeyError):
            pass
        return False

    def _check_arch(self, fail=False):
        """Check if architecture is the same"""
        same_arch = OSInfo(self.container_root).is_same_arch()
        if same_arch is None:
            return True
        if not same_arch:
            if fail:
                Msg().err("Error: host and container architectures mismatch")
                return False
            Msg().err("Warning: host and container architectures mismatch",
                      l=Msg.WAR)
        return True

    def _get_qemu(self, return_path=False):
        """Get the qemu binary name if emulation needed"""
        container_qemu_arch = OSInfo(self.container_root).arch("qemu")
        host_qemu_arch = HostInfo().arch("qemu")
        if not (container_qemu_arch and host_qemu_arch):
            return ""
        if container_qemu_arch == host_qemu_arch:
            return ""
        qemu_filename = "qemu-%s" % container_qemu_arch
        qemu_path = FileUtil(qemu_filename).find_exec()
        if not qemu_path:
            Msg().err("Warning: qemu required but not available", l=Msg.WAR)
            return ""
        return qemu_path if return_path else qemu_filename

    @staticmethod
    def _pty_preexec(slave):
        """Return a preexec callback that makes slave the controlling tty"""
        def _preexec():
            os.setsid()
            try:
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            except (IOError, OSError):
                pass
        return _preexec

    @staticmethod
    def _pty_winsize(master):
        """Copy the terminal size to the pseudo terminal

        A detached container (-d) has a terminal neither on stdout nor on
        stdin, so a sane default is applied instead of the 0x0 a fresh pty
        starts with; attach then renders in a usable geometry.
        """
        winsize = None
        for stream in (sys.stdout, sys.stdin):
            try:
                winsize = fcntl.ioctl(stream.fileno(),
                                      termios.TIOCGWINSZ,
                                      struct.pack("HHHH", 0, 0, 0, 0))
                break
            except (IOError, OSError, AttributeError, ValueError,
                    struct.error):
                winsize = None
        if winsize is None:
            winsize = struct.pack("HHHH", 24, 80, 0, 0)
        try:
            fcntl.ioctl(master, termios.TIOCSWINSZ, winsize)
        except (IOError, OSError, struct.error):
            pass

    @staticmethod
    def _local_winsize():
        """(columns, rows) of the host terminal, None when there is none"""
        for stream in (sys.stdout, sys.stdin):
            try:
                packed = fcntl.ioctl(stream.fileno(), termios.TIOCGWINSZ,
                                     struct.pack("HHHH", 0, 0, 0, 0))
                (rows, columns, dummy, dummy2) = struct.unpack("HHHH", packed)
            except (IOError, OSError, AttributeError, ValueError,
                    struct.error):
                continue
            if rows and columns:
                return (columns, rows)
        return None

    @staticmethod
    def _apply_winsize(master, columns, rows):
        """Set the size of a pseudo terminal"""
        try:
            fcntl.ioctl(master, termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, columns, 0, 0))
        except (IOError, OSError, struct.error):
            pass

    def _relay_winsize(self, master, state):
        """Forward a host or attach terminal resize to the container pty

        state is a mutable dict keeping the last seen host size and the
        last seen stamp of the resize channel written by attach.
        """
        size = self._local_winsize()
        if size and size != state.get("host"):
            state["host"] = size
            self._apply_winsize(master, size[0], size[1])
        path = state.get("path")
        if not path:
            return
        try:
            info = os.stat(path)
        except OSError:
            return
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp == state.get("stamp"):
            return
        state["stamp"] = stamp
        try:
            with open(path, "r") as filep:
                data = filep.read(64).strip()
        except (IOError, OSError):
            return
        match = re.match(r"^(\d+)x(\d+)$", data)
        if not match:
            return
        columns = int(match.group(1))
        rows = int(match.group(2))
        if columns and rows:
            self._apply_winsize(master, columns, rows)
            state["host"] = (columns, rows)

    def _stdin_attached(self):
        """Hand stdin to the container when -i or stdin is a terminal"""
        return bool(self.opt.get("interactive")) or sys.stdin.isatty()

    def _stdin_handle(self):
        """Open /dev/null when stdin must not reach the container"""
        if self._stdin_attached():
            return None
        try:
            return open(os.devnull, "r")
        except (IOError, OSError):
            return None

    def _no_new_privs(self):
        """Set the no-new-privileges process flag when docker asks for it

        The flag is inherited across fork and exec, so setting it on the
        engine process covers the container tree in the P, F and S modes.
        """
        if not self.opt.get("nonewprivs"):
            return
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.prctl(38, 1, 0, 0, 0) != 0:     # PR_SET_NO_NEW_PRIVS
                Msg().out("Warning: cannot set no-new-privileges",
                          l=Msg.WAR)
        except (OSError, AttributeError) as error:
            Msg().out("Warning: cannot set no-new-privileges:",
                      str(error), l=Msg.WAR)

    def _readonly_wrap(self, cmd_l):
        """Run the engine with a read-only root filesystem when asked to"""
        if not self.opt.get("readonly"):
            return cmd_l
        mode = ""
        if self.exec_mode is not None:
            mode = str(self.exec_mode.get_mode())
        if mode.startswith("R"):
            return cmd_l       # the OCI spec makes the rootfs read-only
        if mode[:1] not in ("P", "F") or not self.container_root:
            return cmd_l
        return readonly_argv(self.container_root, cmd_l)

    def _exec_command(self, cmd_l, env=None, cwd=None, capture=False):
        """Run the container command honouring -i and -t"""
        self._no_new_privs()
        cmd_l = self._readonly_wrap(cmd_l)
        if capture or not self.opt.get("tty"):
            return self._exec_command_nopty(cmd_l, env, cwd, capture)
        return self._exec_command_pty(cmd_l, env, cwd)

    @staticmethod
    def _run_captured(cmd_l, env=None, cwd=None):
        """Run a command with captured output; returns (status, text)"""
        try:
            proc = subprocess.Popen(
                cmd_l, shell=False, close_fds=False, env=env, cwd=cwd,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT)
            (output, dummy) = proc.communicate()
        except (OSError, ValueError) as error:
            Msg().err("Error: executing container:", str(error))
            return (1, str(error))
        if not isinstance(output, str):
            output = output.decode("utf-8", "replace")
        return (proc.returncode, output)

    def _exec_command_nopty(self, cmd_l, env=None, cwd=None, capture=False):
        """Run the container command with inherited or closed stdin"""
        if capture:
            return ExecutionEngineCommon._run_captured(cmd_l, env, cwd)
        stdin = self._stdin_handle()
        try:
            return subprocess.call(cmd_l, shell=False, close_fds=False,
                                   env=env, cwd=cwd, stdin=stdin)
        except (OSError, ValueError) as error:
            Msg().err("Error: executing container:", str(error))
            return 1
        finally:
            if stdin is not None:
                stdin.close()

    def _exec_command_pty(self, cmd_l, env=None, cwd=None):
        """Run the container command attached to a pseudo terminal

        Used for -t when the caller (cron, CI, a pipe) has no terminal
        of its own. stdin is relayed only with -i or when the host stdin
        is already a terminal.
        """
        try:
            (master, slave) = os.openpty()
        except (OSError, AttributeError) as error:
            Msg().err("Error: cannot allocate a pseudo terminal:",
                      str(error))
            return self._exec_command_nopty(cmd_l, env, cwd)
        relay_stdin = self._stdin_attached()
        stdin_fd = sys.stdin.fileno() if relay_stdin else None
        saved_attrs = None
        if relay_stdin and sys.stdin.isatty():
            try:
                saved_attrs = termios.tcgetattr(stdin_fd)
                tty.setraw(stdin_fd)
            except (termios.error, IOError, OSError):
                saved_attrs = None
        self._pty_winsize(master)
        preexec = self._pty_preexec(slave) if self.opt.get("tty") else None
        try:
            proc = subprocess.Popen(
                cmd_l, stdin=slave, stdout=slave, stderr=slave,
                shell=False, close_fds=False, env=env, cwd=cwd,
                preexec_fn=preexec)
        except (OSError, ValueError) as error:
            Msg().err("Error: executing container:", str(error))
            os.close(slave)
            os.close(master)
            if saved_attrs is not None:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, saved_attrs)
            return 1
        os.close(slave)
        try:
            status = self._relay_pty(master, proc, stdin_fd)
        finally:
            if saved_attrs is not None:
                try:
                    termios.tcsetattr(stdin_fd, termios.TCSADRAIN,
                                      saved_attrs)
                except (termios.error, IOError, OSError):
                    pass
            try:
                os.close(master)
            except OSError:
                pass
        return status

    def _relay_pty(self, master, proc, stdin_fd=None):
        """Relay data between a pseudo terminal and the host stdio

        A host terminal resize and the size attach writes to the
        container resize channel are applied to the pty while relaying.
        """
        out_fd = sys.stdout.fileno()
        state = {"host": self._local_winsize(), "path": "", "stamp": None}
        if self.container_dir:
            state["path"] = os.path.join(self.container_dir, "resize")
        while True:
            self._relay_winsize(master, state)
            read_fds = [master]
            if stdin_fd is not None:
                read_fds.append(stdin_fd)
            try:
                readable = select.select(read_fds, [], [], 0.2)[0]
            except (select.error, OSError, ValueError):
                break
            for fd in readable:
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    data = b""
                if not data:
                    if fd == stdin_fd:
                        stdin_fd = None
                    continue
                try:
                    if fd == master:
                        os.write(out_fd, data)
                    else:
                        os.write(master, data)
                except (OSError, IOError):
                    return proc.wait()
            if proc.poll() is not None:
                break
        while True:
            try:
                readable = select.select([master], [], [], 0.2)[0]
            except (select.error, OSError, ValueError):
                break
            if not readable:
                break
            try:
                data = os.read(master, 4096)
            except OSError:
                break
            if not data:
                break
            try:
                os.write(out_fd, data)
            except (OSError, IOError):
                break
        try:
            return proc.wait()
        except OSError:
            return 1


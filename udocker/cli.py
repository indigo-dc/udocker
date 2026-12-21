# -*- coding: utf-8 -*-
"""udocker Command Line Interface implementation"""

import fnmatch
import os
import subprocess
import sys
import string
import json
import random
import hashlib
import shutil
import socket
import time
import calendar
import ctypes
import threading
from getpass import getpass

from udocker import __version__
try:
    from udocker._buildinfo import BUILD_COMMIT, BUILD_DATE
except ImportError:
    BUILD_COMMIT = ""
    BUILD_DATE = ""

API_VERSION = "1.44"
MIN_API_VERSION = "1.24"
from udocker.config import Config
from udocker.msg import Msg
from udocker import help as help_page
from udocker.docker import DockerIoAPI
from udocker.localfile import LocalFileAPI
from udocker.helper.keystore import KeyStore
from udocker.helper.hostinfo import HostInfo
from udocker.helper.unique import Unique
from udocker.container.structure import ContainerStructure
from udocker.container.dockerfile import DockerfileParser, ContainerBuilder
from udocker.engine.execmode import ExecutionMode
from udocker.engine.nvidia import NvidiaMode
from udocker.tools import UdockerTools, container_hex_id, container_short_id
from udocker.utils.fileutil import FileUtil
from udocker.utils.uenv import Uenv
from udocker.utils.filebind import FileBind
from udocker.utils.mountpoint import MountPoint
from udocker.utils.portforward import PortForwarder
from udocker.utils.portforward import expand_port_spec
from udocker.utils.portforward import parse_port_spec
from udocker.utils.containerpath import container_realpath
from udocker.utils.gotemplate import render as render_template
from udocker.utils.gotemplate import render_table
from udocker.utils import ulimits as ulimits_util
from udocker.utils import capabilities as capabilities_util
from udocker.utils import cpulimit
from udocker import supervisor
from udocker.selfexec import child_argv
from udocker import extras
from udocker import compose
from udocker import manifest as manifest_lists

# if Python 3
if sys.version_info[0] >= 3:
    BUILTIN = "builtins"
    GET_INPUT = input
else:
    BUILTIN = "__builtin__"
    # Xpylint: disable=undefined-variable
    GET_INPUT = raw_input


PROGRAM_NAME = "udocker"

# docker's own Usage: lines (docker CLI v29.9.3 --help), so argument errors
# read like the original. A command called with too few arguments is a usage
# error; an unknown flag is a flag error with exit status 125.
DOCKER_USAGE = {
    "run": "run [OPTIONS] IMAGE [COMMAND] [ARG...]",
    "create": "create [OPTIONS] IMAGE [COMMAND] [ARG...]",
    "exec": "exec [OPTIONS] CONTAINER COMMAND [ARG...]",
    "start": "start [OPTIONS] CONTAINER [CONTAINER...]",
    "stop": "stop [OPTIONS] CONTAINER [CONTAINER...]",
    "restart": "restart [OPTIONS] CONTAINER [CONTAINER...]",
    "kill": "kill [OPTIONS] CONTAINER [CONTAINER...]",
    "rm": "rm [OPTIONS] CONTAINER [CONTAINER...]",
    "logs": "logs [OPTIONS] CONTAINER",
    "port": "port CONTAINER [PRIVATE_PORT[/PROTO]]",
    "attach": "attach [OPTIONS] CONTAINER",
    "top": "top CONTAINER [ps OPTIONS]",
    "stats": "stats [OPTIONS] [CONTAINER...]",
    "diff": "diff CONTAINER",
    "wait": "wait CONTAINER [CONTAINER...]",
    "pause": "pause CONTAINER [CONTAINER...]",
    "unpause": "unpause CONTAINER [CONTAINER...]",
    "update": "update [OPTIONS] CONTAINER [CONTAINER...]",
    "inspect": "inspect [OPTIONS] NAME|ID [NAME|ID...]",
    "commit": "commit [OPTIONS] CONTAINER [REPOSITORY[:TAG]]",
    "cp": "cp [OPTIONS] CONTAINER:SRC_PATH DEST_PATH|-",
    "export": "export [OPTIONS] CONTAINER",
    "rename": "rename CONTAINER NEW_NAME",
    "ps": "ps [OPTIONS]",
    "images": "images [OPTIONS] [REPOSITORY[:TAG]]",
    "pull": "pull [OPTIONS] NAME[:TAG|@DIGEST]",
    "push": "push [OPTIONS] NAME[:TAG]",
    "rmi": "rmi [OPTIONS] IMAGE [IMAGE...]",
    "save": "save [OPTIONS] IMAGE [IMAGE...]",
    "load": "load [OPTIONS]",
    "tag": "tag SOURCE_IMAGE[:TAG] TARGET_IMAGE[:TAG]",
    "history": "history [OPTIONS] IMAGE",
    "build": "build [OPTIONS] PATH | URL | -",
    "version": "version [OPTIONS]",
    "info": "info [OPTIONS]",
    "events": "events [OPTIONS]",
    "login": "login [OPTIONS] [SERVER]",
    "logout": "logout [SERVER]",
    "search": "search [OPTIONS] TERM",
    "import": "import [OPTIONS] file|URL|- [REPOSITORY[:TAG]]",
}

# docker's argument count per top level command: (minimum, maximum), None
# meaning unbounded. Checked before any setup, so a wrong command line never
# creates the repository or starts the tools installation.
DOCKER_ARITY = {
    "run": (1, None), "create": (1, None), "exec": (2, None),
    "start": (1, None), "stop": (1, None), "restart": (1, None),
    "kill": (1, None), "rm": (1, None), "rmi": (1, None),
    "inspect": (1, None), "save": (1, None), "update": (1, None),
    "top": (1, None), "stats": (0, None), "wait": (1, None),
    "pause": (1, None), "unpause": (1, None), "diff": (1, None),
    "logs": (1, 1), "port": (1, 2), "attach": (1, 1), "export": (1, 1),
    "commit": (1, 2), "import": (1, 2), "pull": (1, 1), "push": (1, 1),
    "search": (1, 1), "tag": (2, 2), "rename": (2, 2), "cp": (2, 2),
    "build": (1, 1), "history": (1, 1), "ps": (0, 0), "version": (0, 0),
    "info": (0, 0), "events": (0, 0), "load": (0, 0),
    "images": (0, 1), "login": (0, 1), "logout": (0, 1),
}


def _arguments(count):
    """'1 argument' / '2 arguments'"""
    return "%d %s" % (count, "argument" if count == 1 else "arguments")


def docker_usage_error(command, minimum=1, maximum=None):
    """Print docker's error block for a wrong number of arguments"""
    use = DOCKER_USAGE.get(command, command + " [OPTIONS]")
    if maximum == 0:
        verb, count, hint = "accepts", "no arguments", "Run"
    elif maximum is not None and maximum == minimum:
        verb, count, hint = "requires", _arguments(minimum), "Run"
    elif maximum is None:
        verb, hint = "requires", "See"
        count = "at least " + _arguments(minimum)
    elif minimum == 0:
        verb, count, hint = "requires", "at most " + _arguments(maximum), "Run"
    else:
        verb = "requires"
        count = "at least %d and at most %d arguments" % (minimum, maximum)
        hint = "Run"
    Msg().err(
        "%s: '%s %s' %s %s" % (
            PROGRAM_NAME, PROGRAM_NAME, command, verb, count) +
        "\n\nUsage:  %s %s" % (PROGRAM_NAME, use) +
        "\n\n%s '%s %s --help' for more information" % (
            hint, PROGRAM_NAME, command))


def docker_flag_error(command, flag, global_option=False):
    """Print docker's error block for an unknown flag (exit status 125)"""
    if global_option:
        path = PROGRAM_NAME
        use = PROGRAM_NAME + " [OPTIONS] COMMAND [ARG...]"
    else:
        path = PROGRAM_NAME + " " + command
        use = PROGRAM_NAME + " " + DOCKER_USAGE.get(
            command, command + " [OPTIONS]")
    Msg().err("unknown flag: %s\n\nUsage:  %s\n\n"
              "Run '%s --help' for more information" % (flag, use, path))


def docker_daemon_error(message):
    """Print the docker envelope for an error its daemon would return"""
    Msg().err("Error response from daemon: " + message)


def _parse_timestamp(timestamp):
    """Epoch seconds of an ISO-8601 UTC timestamp, None if unparsable"""
    if not isinstance(timestamp, str) or len(timestamp) < 19:
        return None
    try:
        parsed = time.strptime(timestamp[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return calendar.timegm(parsed)


def _familiar_name(imagerepo, tag=None):
    """docker's familiar image name: no docker.io/ and no library/ prefix"""
    name = str(imagerepo)
    if name.startswith("docker.io/"):
        name = name[len("docker.io/"):]
    if name.startswith("library/"):
        name = name[len("library/"):]
    if tag:
        return name + ":" + tag
    return name


def _human_duration(seconds):
    """Docker style duration: 3 minutes, 2 hours, 5 days"""
    seconds = max(int(seconds), 0)
    for size, name in ((31536000, "year"), (2592000, "month"),
                       (604800, "week"), (86400, "day"),
                       (3600, "hour"), (60, "minute"), (1, "second")):
        value = seconds // size
        if value:
            return "%d %s%s" % (value, name, "" if value == 1 else "s")
    return "0 seconds"


def _relative_time(timestamp):
    """Human readable age of a timestamp, as docker prints it in CREATED"""
    epoch = _parse_timestamp(timestamp)
    if epoch is None:
        return ""
    return _human_duration(time.time() - epoch) + " ago"


_BUILD_INFO = []


def _debug_enabled():
    """True when the CLI runs with -D/--debug"""
    try:
        return int(Msg.level) >= int(Msg.DBG)
    except (TypeError, ValueError):
        return False


def _os_pretty_name():
    """The distribution name docker info prints as Operating System"""
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        try:
            with open(path, "r") as filep:
                for line in filep:
                    if line.startswith("PRETTY_NAME="):
                        return line.split("=", 1)[1].strip().strip("\"'")
        except (IOError, OSError):
            continue
    return "linux"


def _build_info():
    """Git commit and build date: baked at install/build, else git, else unknown"""
    if _BUILD_INFO:
        return _BUILD_INFO[0]
    (commit, built) = (BUILD_COMMIT or "unknown", BUILD_DATE or "unknown")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if commit == "unknown" or built == "unknown":
        try:
            env = dict(os.environ)
            env.update({"LC_ALL": "C", "LANG": "C"})
            proc = subprocess.Popen(
                ["git", "-C", root, "log", "-1", "--format=%h%n%cd",
                 "--date=format:%a %b %e %H:%M:%S %Y"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                universal_newlines=True, env=env)
            (text, dummy) = proc.communicate(timeout=2)
            if proc.returncode == 0:
                lines = (text or "").strip().splitlines()
                if len(lines) >= 2:
                    (commit, built) = (lines[0], lines[1])
        except (OSError, subprocess.SubprocessError):
            pass
    _BUILD_INFO.append((commit, built,))
    return (commit, built)


def _version_cell(indent, name, value):
    """One docker version line: key cell of the tabwriter minimum width 20"""
    return (" " * indent + name + ":").ljust(20) + str(value)


def _version_model():
    """The docker version blocks: client fields and the Engine component"""
    (commit, built) = _build_info()
    arch = HostInfo().arch() or "unknown"
    client = {
        "Version": __version__,
        "ApiVersion": API_VERSION,
        "DefaultAPIVersion": API_VERSION,
        "GitCommit": commit,
        "GoVersion": "python %s" % sys.version.split()[0],
        "Os": "linux",
        "Arch": arch,
        "BuildTime": built,
        "Context": "default",
    }
    details = {
        "ApiVersion": API_VERSION,
        "MinAPIVersion": MIN_API_VERSION,
        "GoVersion": client["GoVersion"],
        "GitCommit": commit,
        "BuildTime": built,
        "Os": "linux",
        "Arch": arch,
        "Experimental": "false",
    }
    server = {
        "Platform": {"Name": "udocker"},
        "Version": __version__,
        "ApiVersion": API_VERSION,
        "MinAPIVersion": MIN_API_VERSION,
        "Os": "linux",
        "Arch": arch,
        "Components": [{"Name": "Engine", "Version": __version__,
                        "Details": details}],
        "GitCommit": commit,
        "GoVersion": client["GoVersion"],
        "KernelVersion": HostInfo().oskernel() or "",
        "Experimental": False,
        "BuildTime": built,
    }
    return (client, server)


def _version_lines(client, server):
    """The docker version text: client block, blank line, server components"""
    lines = ["Client:"]
    lines.append(_version_cell(1, "Version", client["Version"]))
    api_version = client["ApiVersion"]
    default = client.get("DefaultAPIVersion", "")
    if default and default != api_version:
        api_version += " (downgraded from %s)" % default
    lines.append(_version_cell(1, "API version", api_version))
    lines.append(_version_cell(1, "Go version", client["GoVersion"]))
    lines.append(_version_cell(1, "Git commit", client["GitCommit"]))
    lines.append(_version_cell(1, "Built", client["BuildTime"]))
    lines.append(_version_cell(1, "OS/Arch", "%s/%s"
                               % (client["Os"], client["Arch"])))
    lines.append(_version_cell(1, "Context", client["Context"]))
    lines.append("")
    platform = (server.get("Platform") or {}).get("Name", "")
    lines.append("Server:" + (" " + platform if platform else ""))
    for component in server.get("Components") or []:
        lines.append(" %s:" % component["Name"])
        details = component.get("Details") or {}
        if component["Name"] != "Engine":
            lines.append(_version_cell(2, "Version",
                                       component.get("Version", "")))
            for key in sorted(details):
                lines.append(_version_cell(2, key, details[key]))
            continue
        lines.append(_version_cell(2, "Version",
                                   component.get("Version", "")))
        lines.append(_version_cell(2, "API version", "%s (minimum version %s)"
                                   % (details.get("ApiVersion", ""),
                                      details.get("MinAPIVersion", ""))))
        lines.append(_version_cell(2, "Go version",
                                   details.get("GoVersion", "")))
        lines.append(_version_cell(2, "Git commit",
                                   details.get("GitCommit", "")))
        lines.append(_version_cell(2, "Built", details.get("BuildTime", "")))
        lines.append(_version_cell(2, "OS/Arch", "%s/%s"
                                   % (details.get("Os", ""),
                                      details.get("Arch", ""))))
        lines.append(_version_cell(2, "Experimental",
                                   details.get("Experimental", "false")))
    return lines


def _container_labels(container_dir):
    """Labels recorded for a container, empty dict when missing"""
    return extras.container_labels(container_dir)


def _parse_time_arg(value):
    """--since/--until: unix or ISO timestamp, or a duration like 10m/1h30m"""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if text.isdigit():
        return float(text)
    epoch = _parse_timestamp(text)
    if epoch is not None:
        return epoch
    units = {"s": 1, "m": 60, "h": 3600}
    total = 0
    index = 0
    while index < len(text):
        start = index
        while index < len(text) and text[index].isdigit():
            index += 1
        if start == index or index >= len(text) or text[index] not in units:
            return None
        total += int(text[start:index]) * units[text[index]]
        index += 1
    return time.time() - total


def _read_state(container_dir):
    """Container state.json as a dict, empty when missing or invalid"""
    if not isinstance(container_dir, (str, bytes)):
        return {}
    try:
        with open(container_dir + "/state.json", "r") as filep:
            state = json.load(filep)
    except (IOError, OSError, ValueError, TypeError):
        return {}
    return state if isinstance(state, dict) else {}


def _docker_status(container_dir, status):
    """Docker style STATUS column of a container"""
    if status == "Created":
        return "Created"
    state = _read_state(container_dir)
    epoch = _parse_timestamp(state.get("timestamp", ""))
    age = _human_duration(time.time() - epoch) if epoch else ""
    if status in ("Running", "Paused"):
        if not age:
            status_text = "Up"
        elif age == "0 seconds":
            status_text = "Up Less than a second"
        else:
            status_text = "Up " + age
        return status_text + (" (Paused)" if status == "Paused" else "")
    suffix = " " + age + " ago" if age else ""
    if status == "Interrupted":
        return "Exited (137)" + suffix
    return status + suffix


def _as_command_list(value):
    """Normalize a Cmd/Entrypoint metadata value to a list of tokens"""
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str):
        return value.split()
    return []


def _format_command(parts, no_trunc=False):
    """COMMAND column text: quoted and truncated like docker"""
    text = " ".join(parts)
    if not text:
        return ""
    text = '"' + text + '"'
    if not no_trunc and len(text) > 20:
        text = text[:20]
    return text


def _container_command(container_dir, no_trunc=False):
    """Docker style COMMAND column built from the container metadata"""
    if not isinstance(container_dir, (str, bytes)):
        return ""
    try:
        with open(container_dir + "/cmd.json", "r") as filep:
            recorded = json.load(filep)
    except (IOError, OSError, ValueError, TypeError):
        recorded = None
    if isinstance(recorded, dict):
        parts = _as_command_list(recorded.get("entrypoint"))
        parts.extend(_as_command_list(recorded.get("cmd")))
        text = _format_command(parts, no_trunc)
        if text:
            return text
    try:
        with open(container_dir + "/container.json", "r") as filep:
            data = json.load(filep)
    except (IOError, OSError, ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    meta = data.get("config") or data.get("container_config") or data
    if not isinstance(meta, dict):
        return ""
    parts = (_as_command_list(meta.get("Entrypoint")) or
             _as_command_list(meta.get("entrypoint")))
    parts = list(parts)
    parts.extend(_as_command_list(meta.get("Cmd")) or
                 _as_command_list(meta.get("cmd")))
    return _format_command(parts, no_trunc)


def _docker_ports(ports):
    """Docker style PORTS column from the recorded port mappings"""
    result = []
    for mapping in ports or []:
        parsed = parse_port_spec(mapping)
        if not parsed:
            result.append(str(mapping))
            continue
        (address, host, container, proto) = parsed
        shown = address or "0.0.0.0"
        if ":" in shown:
            shown = "[%s]" % shown
        result.append("%s:%s->%s/%s" % (shown, host, container, proto))
    return ", ".join(result)


def _status_matches(status, wanted):
    """Does a container status match a docker ps -f status= filter value"""
    if wanted in ("running", "up"):
        return status == "Running"
    if wanted in ("exited", "dead"):
        return status.startswith("Exited") or status == "Interrupted"
    if wanted == "created":
        return status == "Created"
    if wanted == "paused":
        return status == "Paused"
    return False


def _filter_match(container, filters):
    """Apply docker ps --filter key=value items to one container record"""
    for item in filters:
        (key, separator, value) = str(item).partition("=")
        if not separator:
            return False
        values = [entry for entry in value.split(",") if entry]
        if key == "status":
            if not any(_status_matches(container["status"], entry)
                       for entry in values):
                return False
        elif key == "name":
            names = container.get("name") or ""
            if not any(entry in names for entry in values):
                return False
        elif key == "id":
            if not any(container["hex_id"].startswith(entry)
                       for entry in values):
                return False
        elif key in ("ancestor", "image"):
            image = container.get("image") or ""
            if not any(entry in image for entry in values):
                return False
        elif key == "label":
            labels = container.get("labels") or {}
            for entry in values:
                (label_key, separator, label_value) = entry.partition("=")
                if separator:
                    if labels.get(label_key) != label_value:
                        return False
                elif label_key not in labels:
                    return False
        else:
            return False
    return True


class _RunOptions(object):
    """Stand-in for an execution engine when only option values are needed
    (create records the run options before any engine exists)."""

    def __init__(self):
        self.opt = {}


class UdockerCLI(object):
    """Implements most of the command line interface.
    These methods correspond directly to the commands that can
    be invoked via the command line interface.
    """

    STATUS_OK = 0
    STATUS_ERROR = 1
    STATUS_USAGE = 125

    RUN_OPTIONS_NAME = "runopts.json"
    GPUS_NAME = "gpus.json"
    RUN_OPTION_KEYS = ("env", "envfile", "hostname", "domain", "addhost",
                       "dns", "dnssearch", "hostauth", "containerauth",
                       "nometa", "nosysdirs", "bindhome", "hostenv",
                       "netcoop", "netmode", "platform", "kernel", "ulimit",
                       "devices", "readonly", "nonewprivs")

    def __init__(self, localrepo):
        self.localrepo = localrepo
        self.container_started = False
        self.dockerioapi = DockerIoAPI(self.localrepo)
        self.localfileapi = LocalFileAPI(self.localrepo)
        if Config.conf['keystore'].startswith("/"):
            self.keystore = KeyStore(Config.conf['keystore'])
        else:
            self.keystore = KeyStore(self.localrepo.topdir + "/" +
                                     Config.conf['keystore'])

        Msg().out("Debug: LocalRepository topdir is",
                  self.localrepo.topdir, l=Msg.DBG)

    _familiar_name = staticmethod(_familiar_name)

    @staticmethod
    def _argv_option(name):
        """Value of a docker option given after a subcommand.

        CmdParser stops scanning at the first positional argument on purpose,
        so options such as `system df --format json` have to be read from the
        raw command line.
        """
        args = list(sys.argv)
        for index, token in enumerate(args):
            if token.startswith(name + "="):
                return token.split("=", 1)[1]
            if token == name and index + 1 < len(args):
                return args[index + 1]
        return ""

    def _cdrepo(self, cmdp):
        """Select the top directory of a local repository"""
        topdir = cmdp.get("P1")
        if cmdp.missing_options():               # syntax error
            return False

        if not FileUtil(topdir).isdir():
            Msg().out("Warning: localrepo directory is invalid: ",
                      topdir, l=Msg.WAR)
            return False

        self.localrepo.setup(topdir)
        return True

    # ARCHNEW
    def _check_imagespec(self, imagespec, def_imagespec=None):
        """Check image:tag syntax"""
        if (not imagespec) and def_imagespec:
            imagespec = def_imagespec

        try:
            (imagerepo, tag) = imagespec.split("@", 1)
        except (ValueError, AttributeError):
            try:
                (imagerepo, tag) = imagespec.split(":", 1)
            except (ValueError, AttributeError):
                imagerepo = imagespec
                tag = "latest"

        if not (imagerepo and tag and
                (self.dockerioapi.is_repo_name(imagespec) or
                 self.dockerioapi.is_layer_name(imagespec))):
            Msg().err("Error: must specify image:tag or repository/image:tag")
            return (None, None)

        return imagerepo, tag

    def _check_imagerepo(self, imagerepo, def_imagerepo=None):
        """Check image repository syntax"""
        if (not imagerepo) and def_imagerepo:
            imagerepo = def_imagerepo

        if not (imagerepo and
                self.dockerioapi.is_repo_name(imagerepo)):
            Msg().err("Error: enter image or repository/image without tag")
            return None

        return imagerepo

    def _set_repository(self, registry_url, index_url=None,
                        imagerepo=None, http_proxy=None):
        """Select docker repository"""
        transport = "https:"
        if http_proxy:
            self.dockerioapi.set_proxy(http_proxy)

        if registry_url:
            if "://" not in registry_url:
                registry_url = "https://" + registry_url
            self.dockerioapi.set_registry(registry_url)
            if not index_url:
                self.dockerioapi.set_index("")

        if index_url:
            if "://" not in index_url:
                index_url = "https://" + index_url
            self.dockerioapi.set_index(index_url)
            if not registry_url:
                self.dockerioapi.set_registry("")

        if not (registry_url or index_url):
            try:
                if "://" in imagerepo:
                    (transport, dummy, hostname) = imagerepo.split('/')[:3]
                else:
                    (hostname, dummy) = imagerepo.split('/')[:2]
            except (ValueError, IndexError, TypeError):
                return False
            if "." in hostname:
                try:
                    self.dockerioapi.set_registry(Config.conf['docker_registries'][hostname][0])
                    self.dockerioapi.set_index(Config.conf['docker_registries'][hostname][1])
                except (KeyError, NameError, TypeError):
                    self.dockerioapi.set_registry(transport + "//" + hostname)
                    self.dockerioapi.set_index(transport + "//" + hostname)

        Msg().out("Debug: Set registry URL", registry_url, l=Msg.DBG)
        return True

    def _split_imagespec(self, imagerepo):
        """Split image repo into hostname, repo, tag"""
        if not imagerepo:
            return ("", "", "", "")
        transport = ""
        hostname = ""
        image = imagerepo
        tag = ""
        try:
            if "://" in imagerepo:
                (transport, dummy, hostname, image) = imagerepo.split('/', 4)
            elif '/' in imagerepo:
                (hostname, image) = imagerepo.split('/', 1)
        except (ValueError, IndexError, TypeError):
            pass
        if hostname and '.' not in hostname:
            image = hostname + '/' + image
            hostname = ""
        if ':' in image:
            (image, tag) = image.split(':', 1)
        return (transport, hostname, image, tag)

    @staticmethod
    def _container_realpath(container_root, path, follow_final=True):
        """Resolve a path inside the container ROOT without escaping it"""
        return container_realpath(container_root, path, follow_final)

    def _parse_cp_arg(self, arg):
        """Split a cp argument into (container_id, path).
        Returns (None, arg) when the argument is a host path."""
        if not arg:
            return (None, "")
        if ":" in arg:
            (ref, path) = arg.split(":", 1)
            container_id = self.localrepo.get_container_id(ref)
            if container_id:
                return (container_id, path)
        return (None, arg)

    @staticmethod
    def _copy_tree(src, dst):
        """Recursively copy src into dst preserving modes and symlinks"""
        if os.path.exists(dst) and not os.path.isdir(dst):
            return False
        try:
            if not os.path.isdir(dst):
                os.makedirs(dst)
            for name in os.listdir(src):
                srcname = os.path.join(src, name)
                dstname = os.path.join(dst, name)
                if os.path.islink(srcname):
                    if os.path.lexists(dstname):
                        os.unlink(dstname)
                    os.symlink(os.readlink(srcname), dstname)
                elif os.path.isdir(srcname):
                    if not UdockerCLI._copy_tree(srcname, dstname):
                        return False
                else:
                    shutil.copy2(srcname, dstname)
        except (IOError, OSError):
            return False
        try:
            shutil.copystat(src, dst)
        except (IOError, OSError):
            pass
        return True

    @staticmethod
    def _copy_path(src, dst):
        """Copy one file, symlink or directory tree to dst"""
        if not os.path.lexists(src):
            return False
        if os.path.islink(src):
            try:
                if os.path.lexists(dst):
                    os.unlink(dst)
                os.symlink(os.readlink(src), dst)
            except (IOError, OSError):
                return False
            return True
        if os.path.isdir(src):
            return UdockerCLI._copy_tree(src, dst)
        try:
            parent = os.path.dirname(dst)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent)
            shutil.copy2(src, dst)
        except (IOError, OSError):
            return False
        return True

    @staticmethod
    def _write_state(container_dir, status, exitcode=None, ports=None):
        """Record the execution state of a container for ps"""
        supervisor.write_state(container_dir, status, exitcode, ports=ports)

    @staticmethod
    def _ps_record(container, short=False):
        """Docker ps --format json record of one container"""
        status = container.get("status", "")
        if status == "Running":
            state = "running"
        elif status.startswith("Exited") or status == "Interrupted":
            state = "exited"
        elif status == "Paused":
            state = "paused"
        else:
            state = "created"
        created_epoch = container.get("created_epoch") or 0
        created_at = ""
        if created_epoch:
            created_at = time.strftime(
                "%Y-%m-%d %H:%M:%S %z", time.localtime(created_epoch))
        container_id = (container.get("hex_id") or
                        container_hex_id(container.get("container_id", "")))
        return {
            "Command": container.get("command", ""),
            "CreatedAt": created_at,
            "ID": container_id[:12] if short else container_id,
            "Image": container.get("image", ""),
            "Labels": ",".join("%s=%s" % item for item in
                               sorted((container.get("labels") or {}).items())),
            "LocalVolumes": "0",
            "Mounts": "",
            "Names": container.get("name", ""),
            "Networks": "host",
            "Ports": container.get("ports", ""),
            "RunningFor": container.get("created", ""),
            "Size": "0B",
            "State": state,
            "Status": container.get("docker_status", ""),
        }

    @staticmethod
    def _container_status(container_dir):
        """Compute the docker-like status of a container"""
        if not isinstance(container_dir, (str, bytes)):
            return "Created"
        try:
            with open(container_dir + "/state.json", "r") as filep:
                state = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            return "Created"
        status = state.get("status", "")
        if status in ("running", "paused"):
            try:
                os.kill(int(state.get("pid", 0)), 0)
            except (OSError, ValueError, TypeError):
                return "Interrupted"
            return "Running" if status == "running" else "Paused"
        if status == "exited":
            return "Exited (%s)" % state.get("exitcode", "?")
        if status == "interrupted":
            return "Interrupted"
        return "Created"

    @staticmethod
    def _free_tcp_port():
        """Pick a free TCP port for -P and host port allocation"""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("0.0.0.0", 0))
            return sock.getsockname()[1]
        except (OSError, ValueError):
            return 0
        finally:
            sock.close()

    def _expand_publish_all(self, exec_engine, container_id):
        """Map the image ExposedPorts to free host ports for -P
        The mappings are explicit afterwards: PRoot publishes them with
        -p in P modes and the userspace forwarder does it in F/R/S modes.
        """
        if not isinstance(getattr(exec_engine, "opt", None), dict):
            return True
        if not exec_engine.opt.get("netcoop"):
            return True
        container_structure = ContainerStructure(self.localrepo,
                                                 container_id)
        (dummy, container_json) = container_structure.get_container_attr()
        exposed = []
        if container_json:
            exposed = container_structure.get_container_meta(
                "ExposedPorts", [], container_json)
        exposed = list(exposed or [])
        exposed.extend(exec_engine.opt.get("expose") or [])
        for port in exposed:
            # metadata dicts are flattened to "key:value" strings by
            # ContainerStructure, so "8080/tcp:{}" -> port "8080/tcp"
            port_str = str(port).split(":", 1)[0]
            port_spec = port_str.split("/")[0]
            proto = "tcp"
            if "/" in port_str:
                proto = port_str.split("/", 1)[1]
            if proto != "tcp":
                Msg().out("Warning: -P publishes TCP ports only, skipping:",
                          port_str, l=Msg.WAR)
                continue
            host_port = self._free_tcp_port()
            if not host_port:
                Msg().err("Error: cannot find a free host port for:", port)
                return False
            mapping = "%d:%s" % (host_port, port_spec)
            if mapping not in exec_engine.opt["portsmap"]:
                exec_engine.opt["portsmap"].append(mapping)
        # the mappings are explicit now, avoid the engine -P warnings
        exec_engine.opt["netcoop"] = False
        return True

    def _expand_volumes_from(self, exec_engine):
        """Append the volumes of containers named with --volumes-from"""
        if not isinstance(getattr(exec_engine, "opt", None), dict):
            return True
        refs = exec_engine.opt.get("volfrom")
        if not isinstance(refs, (list, tuple)):
            return True
        for ref in refs:
            ref_id = self.localrepo.get_container_id(ref)
            if not ref_id:
                Msg().err("Error: --volumes-from container not found:", ref)
                return False
            ref_dir = self.localrepo.cd_container(ref_id) or ""
            volumes = []
            try:
                with open(ref_dir + "/volumes.json", "r") as filep:
                    volumes = json.load(filep)
            except (IOError, OSError, ValueError, TypeError):
                volumes = []
            if not volumes:
                Msg().out("Warning: container has no recorded volumes:",
                          ref, l=Msg.WAR)
                continue
            for vol in volumes:
                if vol not in exec_engine.opt["vol"]:
                    exec_engine.opt["vol"].append(vol)
        return True

    @staticmethod
    def _save_run_volumes(container_dir, volumes):
        """Remember the volume bindings for later --volumes-from"""
        if not isinstance(container_dir, str):
            return
        try:
            with open(container_dir + "/volumes.json", "w") as filep:
                json.dump(list(volumes), filep)
        except (IOError, OSError, ValueError, TypeError):
            pass

    @staticmethod
    def _duration_seconds(value):
        """Docker duration ('30s', '1m30s', bare seconds) to float seconds"""
        if value in (None, False, ""):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value).strip().lower()
        try:
            return float(text)
        except ValueError:
            pass
        units = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3,
                 "s": 1.0, "m": 60.0, "h": 3600.0}
        total = 0.0
        index = 0
        while index < len(text):
            start = index
            while index < len(text) and (text[index].isdigit() or
                                         text[index] == "."):
                index += 1
            if start == index or index >= len(text) or text[index] not in units:
                return None
            total += float(text[start:index]) * units[text[index]]
            index += 1
        return total

    @staticmethod
    def _image_healthcheck(container_dir):
        """Healthcheck mapping from the image metadata, empty when absent"""
        if not isinstance(container_dir, (str, bytes)):
            return {}
        try:
            with open(container_dir + "/container.json", "r") as filep:
                data = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}
        meta = data.get("config") or data.get("container_config") or data
        if not isinstance(meta, dict):
            return {}
        health = meta.get("Healthcheck")
        return dict(health) if isinstance(health, dict) else {}

    def _health_config(self, container_dir, opt):
        """Merge image healthcheck metadata with the run --health-* flags"""
        if opt.get("nohealthcheck"):
            return None
        config = self._image_healthcheck(container_dir)
        for key in ("Interval", "Timeout", "StartPeriod"):
            if key in config:
                try:
                    config[key] = float(config[key]) / 1000000000.0
                except (TypeError, ValueError):
                    config.pop(key, None)
        command = opt.get("healthcmd")
        if command:
            value = str(command)
            if value.strip().upper() == "NONE":
                return None
            config["Test"] = ["CMD-SHELL", value]
        for key, optkey in (("Interval", "healthinterval"),
                            ("Timeout", "healthtimeout"),
                            ("StartPeriod", "healthstartperiod")):
            seconds = self._duration_seconds(opt.get(optkey))
            if seconds is not None:
                config[key] = seconds
        retries = opt.get("healthretries")
        if retries not in (None, False, ""):
            try:
                config["Retries"] = int(retries)
            except (TypeError, ValueError):
                return None
        if not config.get("Test"):
            return None
        config.setdefault("Interval", 30.0)
        config.setdefault("Timeout", 30.0)
        config.setdefault("Retries", 3)
        config.setdefault("StartPeriod", 0.0)
        return config

    @staticmethod
    def _valid_restart_policy(policy):
        """Is the restart policy one docker understands"""
        text = str(policy or "").strip().lower()
        if text in ("no", "always", "unless-stopped", "on-failure"):
            return True
        if text.startswith("on-failure:"):
            return text.split(":", 1)[1].isdigit()
        return False

    @staticmethod
    def _restart_requested(policy, exit_status, container_dir):
        """Should the detached monitor run the container again"""
        text = str(policy or "").strip().lower()
        if not text or text == "no":
            return False
        if not isinstance(container_dir, str) or not container_dir:
            return False
        if os.path.exists(os.path.join(container_dir,
                                       supervisor.STOPPING_NAME)):
            return False
        if text in ("always", "unless-stopped"):
            return True
        if not text.startswith("on-failure") or exit_status == 0:
            return False
        if ":" not in text:
            return True
        try:
            maximum = int(text.split(":", 1)[1])
        except ValueError:
            return False
        count_file = os.path.join(container_dir, "restarts")
        try:
            with open(count_file, "r") as filep:
                count = int(filep.read().strip() or 0)
        except (IOError, OSError, ValueError):
            count = 0
        if count >= maximum:
            return False
        try:
            with open(count_file, "w") as filep:
                filep.write(str(count + 1))
        except (IOError, OSError):
            return False
        return True

    @staticmethod
    def _stop_config(container_dir):
        """Signal and timeout recorded for docker stop"""
        if not isinstance(container_dir, str):
            return {}
        try:
            with open(container_dir + "/stop.json", "r") as filep:
                config = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            return {}
        return config if isinstance(config, dict) else {}

    @staticmethod
    def _save_stop_config(container_dir, signal, timeout):
        """Record the stop signal and timeout of the last run"""
        if not isinstance(container_dir, str):
            return
        config = {"signal": str(signal or ""), "timeout": timeout}
        try:
            with open(container_dir + "/stop.json", "w") as filep:
                json.dump(config, filep)
        except (IOError, OSError, ValueError, TypeError):
            pass

    @staticmethod
    def _image_stop_signal(container_dir):
        """StopSignal declared by the image metadata, empty when absent"""
        if not isinstance(container_dir, (str, bytes)):
            return ""
        try:
            with open(container_dir + "/container.json", "r") as filep:
                data = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            return ""
        if not isinstance(data, dict):
            return ""
        meta = data.get("config") or data.get("container_config") or data
        if not isinstance(meta, dict):
            return ""
        return str(meta.get("StopSignal") or meta.get("stopsignal") or "")

    @staticmethod
    def _expand_mounts(opt):
        """docker --mount type=bind|volume,source=,target= into -v bindings"""
        for spec in opt.get("mount") or []:
            fields = {}
            for part in str(spec).split(","):
                key, separator, value = part.partition("=")
                if not separator:
                    value = "true"           # bare "readonly" flag
                fields[key.strip().lower()] = value.strip()
            kind = fields.get("type", "volume")
            source = (fields.get("source") or fields.get("src") or "")
            target = (fields.get("target") or fields.get("dst") or
                      fields.get("destination") or "")
            if not target:
                return "invalid --mount (no target): %s" % spec
            readonly = (fields.get("readonly", "").lower() in
                        ("1", "true", "yes") or
                        fields.get("ro", "").lower() in ("1", "true", "yes"))
            if kind == "tmpfs":
                options = []
                if fields.get("tmpfs-mode"):
                    options.append("mode=" + fields["tmpfs-mode"])
                if fields.get("tmpfs-size"):
                    options.append("size=" + fields["tmpfs-size"])
                if readonly:
                    Msg().out("Warning: read-only tmpfs is not enforced",
                              l=Msg.WAR)
                opt.setdefault("tmpfs", []).append(
                    target + (":" + ",".join(options) if options else ""))
                continue
            if kind == "bind" and not source.startswith("/"):
                return "invalid --mount bind source: %s" % spec
            if kind not in ("bind", "volume"):
                return "unsupported --mount type: %s" % kind
            opt.setdefault("vol", []).append(
                "%s:%s%s" % (source, target, ":ro" if readonly else ""))
        return ""

    @staticmethod
    def _setup_tmpfs(opt, container_dir):
        """Create ephemeral directories for --tmpfs and add them as binds"""
        specs = opt.get("tmpfs") or []
        if not specs:
            return True
        if not container_dir:
            Msg().err("Error: --tmpfs needs a container in the repository")
            return False
        base = os.path.join(container_dir, "tmpfs")
        FileUtil(base).remove(force=True, recursive=True)
        if not FileUtil(base).mkdir():
            Msg().err("Error: cannot create the tmpfs directory:", base)
            return False
        for (index, spec) in enumerate(specs):
            (target, dummy, options) = str(spec).partition(":")
            if not target.startswith("/") or target == "/":
                Msg().err("Error: invalid tmpfs target:", target)
                return False
            mode = 0o1777
            for item in options.split(","):
                (key, separator, value) = item.partition("=")
                if not key:
                    continue
                if key == "mode" and separator:
                    try:
                        mode = int(value, 8)
                    except ValueError:
                        Msg().err("Error: invalid tmpfs mode:", value)
                        return False
                elif key == "size" and separator:
                    Msg().out("Warning: tmpfs size is not enforced rootless:",
                              target, l=Msg.WAR)
                else:
                    Msg().out("Warning: --tmpfs option ignored:", key,
                              l=Msg.WAR)
            path = os.path.join(base, str(index))
            if not FileUtil(path).mkdir():
                Msg().err("Error: cannot create the tmpfs directory:", path)
                return False
            try:
                os.chmod(path, mode)
            except OSError as error:
                Msg().err("Error: cannot chmod the tmpfs directory:",
                          str(error))
                return False
            opt.setdefault("vol", []).append("%s:%s" % (path, target))
        return True

    @staticmethod
    def _apply_resource_limits(opt):
        """Translate docker resource flags into the rootless mechanisms"""
        ulimits = opt.setdefault("ulimit", [])
        if opt.get("memory"):
            try:
                size = ulimits_util.parse_size(opt["memory"])
            except ValueError as error:
                return "invalid --memory: %s" % error
            ulimits.append("as=%d" % size)
        pids = opt.get("pidslimit")
        if pids not in (None, "", False):
            try:
                count = int(pids)
            except (TypeError, ValueError):
                return "invalid --pids-limit: %s" % pids
            if count <= 0 and count != -1:
                return "invalid --pids-limit: %s" % pids
            opt["pids"] = count
        cpus = opt.get("cpus")
        if cpus not in (None, "", False):
            try:
                value = float(cpus)
            except (TypeError, ValueError):
                return "invalid --cpus: %s" % cpus
            if value <= 0:
                return "invalid --cpus: %s" % cpus
            opt["cpus"] = value
        quota = opt.get("cpuquota")
        if quota not in (None, "", False):
            try:
                quota_us = int(quota)
                period = opt.get("cpuperiod")
                period_us = int(period) if period not in (None, "", False) \
                    else 100000
            except (TypeError, ValueError):
                return "invalid --cpu-quota: %s" % quota
            if period_us <= 0:
                return "invalid --cpu-period: %s" % period
            if quota_us > 0:
                if opt.get("cpus"):
                    return "conflicting --cpus and --cpu-quota"
                opt["cpus"] = float(quota_us) / period_us
        shares = opt.get("cpushares")
        if shares not in (None, "", False):
            try:
                value = int(shares)
            except (TypeError, ValueError):
                return "invalid --cpu-shares: %s" % shares
            if value < 0 or value > 262144:
                return "invalid --cpu-shares: %s" % shares
            ratio = min(value or 1024, 1024) / 1024.0
            opt["nice"] = int(round(19 * (1.0 - ratio)))
            if value > 1024:
                Msg().out("Warning: --cpu-shares above 1024 needs root,"
                          " using the default priority", l=Msg.WAR)
        return ulimits_util.hard_limit_error(ulimits)

    @staticmethod
    def _apply_update_limits(opt, container_dir):
        """Limits saved by `udocker update` override the saved argv"""
        if not container_dir:
            return
        update = supervisor.read_update(container_dir)
        for (key, option) in (("memory", "memory"), ("pids", "pidslimit"),
                              ("cpus", "cpus"),
                              ("cpu_shares", "cpushares"),
                              ("cpuset", "cpuset"),
                              ("restart", "restart")):
            if update.get(key) is not None:
                opt[option] = update[key]

    @staticmethod
    def _reset_update_limits(opt, container_dir):
        """An explicit run flag replaces the value saved by `update`"""
        keys = []
        for (key, option) in (("memory", "memory"), ("pids", "pidslimit"),
                              ("cpus", "cpus"),
                              ("cpu_shares", "cpushares"),
                              ("cpuset", "cpuset"),
                              ("restart", "restart")):
            if not opt.get(option):
                continue
            keys.append(key)
        if keys:
            supervisor.clear_update(container_dir, keys)

    @staticmethod
    def _apply_security_options(opt, mode=None):
        """Normalize --cap-drop and --security-opt; return an error or ''

        mode is the resolved execution mode; when it is None (unknown) the
        checks that depend on it stay silent. --cap-drop is applied by the
        runc engine only, and --device needs an Rn mode to create the device
        nodes, so both are reported instead of silently ignored.
        """
        try:
            opt["capdrop"] = capabilities_util.parse(opt.get("capdrop"))
        except ValueError as error:
            return "unknown capability: %s" % error
        if mode is not None and not str(mode).startswith("R"):
            if opt.get("devices"):
                return ("--device: device passthrough needs an R1-R3 execution"
                        " mode; P/F/S cannot create device nodes rootless")
            if opt.get("capdrop"):
                Msg().err("Warning: --cap-drop has no effect in this"
                          " execution mode; the container already runs with"
                          " the unprivileged user's capabilities", l=Msg.WAR)
        nonewprivs = False
        for item in opt.get("securityopt") or []:
            value = str(item).strip()
            (name, separator, flag) = value.partition(":")
            if name != "no-new-privileges":
                Msg().out("Warning: security-opt ignored:", value, l=Msg.WAR)
                continue
            if separator and flag.strip().lower() in ("false", "0", "no"):
                continue
            nonewprivs = True
        opt["nonewprivs"] = nonewprivs
        return ""

    @staticmethod
    def _apply_namespaces(opt, mode=None):
        """Validate --ipc/--pid/--uts and report modes without isolation

        mode is the resolved execution mode of a run; when it is None (the
        create path) only the values are checked and the warnings are left
        to the start.
        """
        ipc = str(opt.get("ipc") or "").strip()
        pid = str(opt.get("pid") or "").strip()
        uts = str(opt.get("uts") or "").strip()
        if ipc and ipc not in ("host", "private", "none", "shareable"):
            return "invalid --ipc: %s" % ipc
        if pid and pid not in ("host", "private"):
            return "invalid --pid: %s" % pid
        if uts and uts not in ("host", "private"):
            return "invalid --uts: %s" % uts
        if uts == "host" and opt.get("hostname"):
            Msg().out("Warning: --hostname is ignored with --uts=host;"
                      " the container shares the host UTS", l=Msg.WAR)
            opt["hostname"] = ""
        if mode is None:
            return ""
        if not str(mode).startswith("R"):
            if ipc in ("private", "none", "shareable"):
                Msg().out("Warning: --ipc is not isolated in this execution"
                          " mode; the host IPC namespace is shared",
                          l=Msg.WAR)
            if pid == "private":
                Msg().out("Warning: --pid is not isolated in this execution"
                          " mode; the host process ids are visible",
                          l=Msg.WAR)
            if uts == "private":
                Msg().out("Warning: --uts is not isolated in this execution"
                          " mode; the host hostname and machine ids are"
                          " visible", l=Msg.WAR)
        elif ipc == "shareable":
            Msg().out("Warning: --ipc=shareable is treated as private;"
                      " containers cannot share it", l=Msg.WAR)
        return ""

    @staticmethod
    def _apply_network(opt, mode=None):
        """Validate --network against the rootless execution modes

        none needs a private network namespace (R modes); host is the
        rootless default; bridge/default cannot be emulated and are
        reported. Port publishing conflicts with an isolated network.
        """
        netmode = str(opt.get("netmode") or "").strip()
        if not netmode or netmode == "host":
            return ""
        if netmode in ("default", "bridge"):
            Msg().out("Warning: bridge networks need root; the host network"
                      " stack is used", l=Msg.WAR)
            return ""
        if netmode != "none":
            return "invalid --network: %s" % netmode
        if mode is not None and not str(mode).startswith("R"):
            return ("--network none needs an R1-R3 execution mode; the host"
                    " stack cannot be isolated")
        if opt.get("portsmap") or opt.get("netcoop"):
            return "conflicting options: port publishing and --network none"
        return ""

    @classmethod
    def _normalize_publish(cls, spec, mode=""):
        """Validate one --publish specification, expand port ranges

        Returns (mappings, error) with one canonical
        "[[addr:]host:]container" string per published port, or an empty
        list and the error. Docker accepts [[addr:]host:]container, port
        ranges and IPv6 literals; the rootless modes cannot bind
        privileged ports and PRoot only remaps ports, so those
        combinations are refused instead of failing halfway. A missing
        host port is replaced by a free one, and IPv6 addresses keep
        their brackets.
        """
        try:
            expanded = expand_port_spec(spec)
        except ValueError as error:
            return ([], str(error))
        if not expanded:
            return ([], "invalid port mapping: %s" % spec)
        mappings = []
        used_hosts = set()
        for (address, host, container, proto) in expanded:
            if proto != "tcp":
                return ([], "cannot publish %s: only tcp ports can be"
                        " forwarded rootless" % spec)
            if host and int(host) < 1024:
                return ([], "cannot publish %s: binding a host port below"
                        " 1024 needs root" % spec)
            if int(container) < 1024 and not str(mode).startswith("P"):
                return ([], "cannot publish %s: a container port below 1024"
                        " needs a P1/P2 execution mode, F/R/S share the host"
                        " network stack" % spec)
            if address and str(mode).startswith("P"):
                return ([], "cannot publish %s on a host address: PRoot"
                        " remaps ports only, use an F or R execution mode"
                        % spec)
            if not host:
                host = str(cls._free_tcp_port())
                while host != "0" and host in used_hosts:
                    host = str(cls._free_tcp_port())
                if host == "0":
                    return ([], "cannot find a free host port for: %s" % spec)
            used_hosts.add(host)
            if address:
                shown = "[%s]" % address if ":" in address else address
                mappings.append("%s:%s:%s" % (shown, host, container))
            else:
                mappings.append("%s:%s" % (host, container))
        return (mappings, "")

    @classmethod
    def _apply_publish(cls, opt, mode=""):
        """Expand the --publish mappings for the rootless modes"""
        if not isinstance(opt, dict):
            return ""
        mappings = []
        for spec in opt.get("portsmap") or []:
            (expanded, error) = cls._normalize_publish(spec, mode)
            if error:
                return error
            for mapping in expanded:
                if mapping not in mappings:
                    mappings.append(mapping)
        opt["portsmap"] = mappings
        return ""

    @staticmethod
    def _apply_shm_size(opt, mode=None):
        """Map --shm-size onto a private /dev/shm

        docker gives every container a private /dev/shm tmpfs; the R
        modes set its size in the OCI spec, the other modes bind an
        ephemeral directory (a tmpfs mount needs privileges, so the size
        cannot be enforced there). With --ipc=host/none docker has no
        private /dev/shm and the size is reported as ignored.
        """
        size = opt.get("shmsize")
        if size in (None, "", 0, "0"):
            opt["shmsize"] = 0
            return ""
        try:
            shm_bytes = ulimits_util.parse_size(size)
        except ValueError as error:
            return "invalid --shm-size: %s" % error
        opt["shmsize"] = shm_bytes
        ipc = str(opt.get("ipc") or "").strip()
        if ipc in ("host", "none"):
            Msg().out("Warning: --shm-size is ignored with --ipc=%s" % ipc,
                      l=Msg.WAR)
            opt["shmsize"] = 0
            return ""
        if mode is None or str(mode).startswith("R"):
            return ""
        opt.setdefault("tmpfs", []).append("/dev/shm:size=%d" % shm_bytes)
        return ""

    def _apply_runtime(self, runtime, container_id):
        """Map a docker --runtime onto the udocker execution mechanism"""
        if not isinstance(container_id, (str, bytes)) or not container_id:
            return "--runtime is not supported with --location"
        name = str(runtime).split("@", 1)[0].split(":", 1)[0].strip().lower()
        if name == "nvidia":
            if not NvidiaMode(self.localrepo, container_id).set_mode():
                return "the nvidia runtime is not available on this host"
            return ""
        if name in ("crun", "io.containerd.crun.v1"):
            return ("runtime crun is not supported rootless: it needs the"
                    " setuid newuidmap helper")
        if name not in ("", "runc", "io.containerd.runc.v1",
                        "io.containerd.runc.v2"):
            return ("runtime %s is not available rootless;"
                    " supported: runc, nvidia" % runtime)
        exec_mode = ExecutionMode(self.localrepo, container_id)
        if str(exec_mode.get_mode()).startswith("R"):
            return ""
        if not exec_mode.set_mode("R1"):
            return "cannot switch the container to the R1 execution mode"
        Msg().out("Info: --runtime=runc uses the R1 execution mode", l=Msg.INF)
        return ""

    @staticmethod
    def _gpus_error(gpus):
        """Validate a docker --gpus selector against the rootless limits"""
        if not gpus:
            return ""
        text = "".join(str(gpus).replace('"', "").replace("'", "").split())
        if text == "all" or text.startswith("all,capabilities="):
            return ""
        return ("--gpus %s: rootless udocker exposes all host GPUs;"
                " use --gpus all" % (gpus,))

    def _apply_gpus(self, gpus, container_id):
        """Map --gpus onto the nvidia mode like --runtime=nvidia does"""
        selector_error = self._gpus_error(gpus)
        if selector_error:
            return selector_error
        if not isinstance(container_id, (str, bytes)) or not container_id:
            return "--gpus is not supported with --location"
        nvidia_mode = NvidiaMode(self.localrepo, container_id)
        if nvidia_mode.get_mode() is True:
            return ""
        if not nvidia_mode.set_mode():
            return "the nvidia runtime is not available on this host"
        return ""

    @staticmethod
    def _in_user_namespace():
        """True when this process already created its own user namespace."""
        return os.environ.get("UDOCKER_USERNS") == "1"

    @staticmethod
    def _enter_user_namespace():
        """Enter a user namespace so RLIMIT_NPROC is scoped per container"""
        if UdockerCLI._in_user_namespace():
            return True
        uid = HostInfo.uid
        gid = HostInfo.gid
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            if libc.unshare(0x10000000) != 0:
                return False
        except OSError:
            return False
        try:
            with open("/proc/self/setgroups", "w") as filep:
                filep.write("deny")
        except OSError:
            pass
        try:
            with open("/proc/self/uid_map", "w") as filep:
                filep.write("%d %d 1" % (uid, uid))
            with open("/proc/self/gid_map", "w") as filep:
                filep.write("%d %d 1" % (gid, gid))
        except OSError:
            return False
        os.environ["UDOCKER_USERNS"] = "1"
        return True

    @staticmethod
    def _write_cidfile(path, container_id):
        """Write the container id to --cidfile, like docker does"""
        if not path:
            return
        try:
            with open(str(path), "w") as handle:
                handle.write(container_id + "\n")
        except (IOError, OSError) as error:
            Msg().err("Error: writing --cidfile:", str(error))

    @staticmethod
    def _labels_with_files(opt):
        """--label plus the KEY=VALUE lines of every --label-file"""
        labels = list(opt.get("labels") or [])
        for path in opt.get("label-file") or []:
            try:
                with open(path, "r") as handle:
                    lines = handle.readlines()
            except (IOError, OSError) as error:
                Msg().err("Error: reading --label-file:", str(error))
                continue
            for line in lines:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                labels.append(line)
        return labels

    @staticmethod
    def _save_labels(container_dir, labels):
        """Remember the container labels for ps/inspect filters"""
        if not isinstance(container_dir, str):
            return
        data = {}
        for item in labels or []:
            (key, separator, value) = str(item).partition("=")
            if key:
                data[key] = value if separator else ""
        try:
            with open(container_dir + "/labels.json", "w") as filep:
                json.dump(data, filep)
        except (IOError, OSError, ValueError, TypeError):
            pass

    @staticmethod
    def _save_run_command(container_dir, opt):
        """Remember the command of the last run for docker ps COMMAND"""
        if not isinstance(container_dir, str):
            return
        data = {
            "entrypoint": opt.get("entryp") or "",
            "cmd": opt.get("cmd") or [],
        }
        try:
            with open(container_dir + "/cmd.json", "w") as filep:
                json.dump(data, filep)
        except (IOError, OSError, ValueError, TypeError):
            pass

    @staticmethod
    def _save_run_options(container_dir, opt):
        """Remember the run options that exec and healthchecks reuse"""
        if not isinstance(container_dir, str) or not isinstance(opt, dict):
            return
        data = {}
        for key in UdockerCLI.RUN_OPTION_KEYS:
            value = opt.get(key)
            if isinstance(value, Uenv):
                value = ["%s=%s" % (name, item) for (name, item) in value]
            elif isinstance(value, (list, tuple)):
                value = list(value)
            if isinstance(value, (str, bool, int, float, list)):
                data[key] = value
        try:
            with open(container_dir + "/" + UdockerCLI.RUN_OPTIONS_NAME,
                      "w") as filep:
                json.dump(data, filep)
        except (IOError, OSError, ValueError, TypeError):
            pass

    @staticmethod
    def _save_gpus(container_dir, gpus):
        """Remember the --gpus request so that inspect can report it"""
        if not isinstance(container_dir, str) or not gpus:
            return
        try:
            with open(container_dir + "/" + UdockerCLI.GPUS_NAME,
                      "w") as filep:
                json.dump({"gpus": str(gpus)}, filep)
        except (IOError, OSError, ValueError, TypeError):
            pass

    @classmethod
    def _recorded_gpus(cls, container_dir):
        """docker DeviceRequests of the recorded --gpus request, None if none"""
        if not isinstance(container_dir, str):
            return None
        try:
            with open(container_dir + "/" + cls.GPUS_NAME, "r") as filep:
                data = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            return None
        if not isinstance(data, dict) or not data.get("gpus"):
            return None
        return [{"Driver": "", "Count": -1, "DeviceIDs": None,
                 "Capabilities": [["gpu"]], "Options": {}}]

    @classmethod
    def _recorded_run_options(cls, container_dir):
        """Run options recorded by the last run, empty dict when missing"""
        options = {}
        try:
            with open(container_dir + "/" + cls.RUN_OPTIONS_NAME,
                      "r") as filep:
                data = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            return options
        if not isinstance(data, dict):
            return options
        for key in cls.RUN_OPTION_KEYS:
            if key in data:
                options[key] = data[key]
        if isinstance(options.get("env"), list):
            options["env"] = Uenv(options["env"])
        return options

    @staticmethod
    def _saved_volumes(container_dir):
        """Volume bindings recorded by the last run, empty list when none"""
        try:
            with open(container_dir + "/volumes.json", "r") as filep:
                specs = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            return []
        return specs if isinstance(specs, list) else []

    @classmethod
    def _apply_recorded_options(cls, exec_engine, container_dir):
        """Give an engine the run options of the container's last run"""
        exec_engine.opt.update(cls._recorded_run_options(container_dir))
        exec_engine.opt["vol"] = cls._saved_volumes(container_dir)

    @staticmethod
    def _start_port_forwarder(exec_engine, exec_mode):
        """Publish container ports where PRoot does not do it.
        F, R and S modes share the host network namespace, so a userspace
        TCP forwarder is enough and requires no privileges.
        Returns a started PortForwarder, None when nothing to do, or
        False on a malformed mapping.
        """
        if not isinstance(getattr(exec_engine, "opt", None), dict):
            return None
        portsmap = exec_engine.opt.get("portsmap") or []
        if not portsmap:
            return None
        mode = exec_mode.get_mode() if exec_mode else ""
        if isinstance(mode, str) and mode.startswith("P"):
            return None
        forwarder = PortForwarder()
        for mapping in portsmap:
            parsed = parse_port_spec(mapping)
            if not parsed or not parsed[1]:
                Msg().err("Error: invalid port mapping:", mapping)
                return False
            (address, host_port, container_port, dummy) = parsed
            if not forwarder.add(host_port, container_port, address):
                forwarder.stop()
                return False
        forwarder.start()
        return forwarder

    def do_mkrepo(self, cmdp):
        """
        mkrepo: create a local repository in a specified directory
        mkrepo <directory>
        """
        topdir = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        if not os.path.exists(topdir):
            self.localrepo.setup(topdir)
            if not self.localrepo.create_repo():
                Msg().err("Error: localrepo creation failure: ", topdir)
                return self.STATUS_ERROR
        else:
            Msg().err("Error: localrepo directory already exists: ", topdir)
            return self.STATUS_ERROR

        return self.STATUS_OK

    @staticmethod
    def _search_records(repo_list):
        """Docker fields of one page of search results"""
        records = []
        for repo in repo_list.get("results") or []:
            description = ""
            for dfield in ("description", "short_description"):
                value = repo.get(dfield)
                if value is not None:
                    for char in value:
                        if char == "\n":
                            break
                        if char in string.printable:
                            description += char
                    break
            records.append({
                "Name": repo.get("name") or repo.get("repo_name") or "",
                "Description": description,
                "StarCount": str(repo.get("star_count") or 0),
                "IsOfficial": str(bool(repo.get("is_official"))).lower(),
            })
        return records

    @staticmethod
    def _search_match(record, filters):
        """docker search --filter: is-official=true|false and stars=N"""
        for item in filters or []:
            key, separator, value = str(item).partition("=")
            if not separator:
                continue
            key = key.strip().lower()
            value = value.strip().lower()
            if key in ("is-official", "is_official"):
                official = record["IsOfficial"] == "true"
                if (value in ("true", "1")) != official:
                    return False
            elif key == "stars":
                try:
                    if int(record["StarCount"]) < int(value):
                        return False
                except (TypeError, ValueError):
                    pass
        return True

    def _search_print_lines(self, repo_list, lines, fmt):
        """Print search results from v1 or v2 API"""
        for repo in repo_list["results"]:
            if "is_official" in repo and repo["is_official"]:
                is_official = "[OK]"
            else:
                is_official = "----"
            description = ""
            for dfield in ("description", "short_description"):
                if dfield in repo and repo[dfield] is not None:
                    for char in repo[dfield]:
                        if char == '\n':
                            break
                        if char in string.printable:
                            description += char
                    break
            name = ""
            for nfield in ("name", "repo_name"):
                if nfield in repo and repo[nfield] is not None:
                    name = repo[nfield]
                    break
            stars = ""
            if "star_count" in repo and repo["star_count"] is not None:
                stars = str(repo["star_count"])
            Msg().out(fmt % (name, is_official, description, stars))
            lines -= 1
            if not lines:
                break

    def _search_repositories(self, expression, pause="", no_trunc="",
                             limit=None, template="", filters=()):
        """Print search header and loop over search results"""
        term_lines, dummy = HostInfo().termsize()
        term_lines -= 2
        fmt = "%-55.80s %8.8s %-70.70s %5.5s"
        if no_trunc:
            fmt = "%-55s %8s %-70s %5s"
        printed = 0
        header = False
        wanted = None
        if limit not in (None, "", False):
            try:
                wanted = int(limit)
            except (TypeError, ValueError):
                Msg().err("Error: invalid --limit value:", limit)
                return self.STATUS_ERROR
        while True:
            repo_list = self.dockerioapi.search_get_page(expression, term_lines)
            if not repo_list:
                return self.STATUS_OK
            for record in self._search_records(repo_list):
                if not self._search_match(record, filters):
                    continue
                if template:
                    Msg().out(render_template(template, record))
                else:
                    if not header:
                        Msg().out(fmt % ("NAME", "OFFICIAL", "DESCRIPTION",
                                         "STARS"), l=Msg.INF)
                        header = True
                    Msg().out(fmt % (
                        record["Name"],
                        "[OK]" if record["IsOfficial"] == "true" else "----",
                        record["Description"], record["StarCount"]))
                printed += 1
                if wanted and printed >= wanted:
                    return self.STATUS_OK
            if self.dockerioapi.search_ended:
                return self.STATUS_OK
            if not pause:
                continue
            try:
                answer = GET_INPUT("[return or q to quit]")
            except EOFError:
                return self.STATUS_OK
            if answer in ('q', 'Q', 'e', 'E'):
                return self.STATUS_OK

    def _list_tags(self, expression):
        """List tags for repository"""
        try:
            for tag in self.dockerioapi.get_tags(expression):
                Msg().out(tag)
            return self.STATUS_OK
        except (KeyError, TypeError, ValueError):
            return self.STATUS_ERROR

    def do_search(self, cmdp):
        """
                search: search dockerhub for container images
        search [options]  <expression>
        -a                                              :do not pause
        --no-trunc                                      :do not trunc lines
        --list-tags                                     :list repository tags
        --index=<url>                ex. https://index.docker.io/v1
        --registry=<url>             ex. https://registry-1.docker.io
        --httpproxy=socks4://user:pass@host:port        :use http proxy
        --httpproxy=socks5://user:pass@host:port        :use http proxy
        --httpproxy=socks4://host:port                  :use http proxy
        --httpproxy=socks5://host:port                  :use http proxy
        --httpproxy=socks4a://user:pass@host:port       :use http proxy
        --httpproxy=socks5h://user:pass@host:port       :use http proxy
        --httpproxy=socks4a://host:port                 :use http proxy
        --httpproxy=socks5h://host:port                 :use http proxy
        """
        pause = not cmdp.get("-a")
        index_url = cmdp.get("--index=")
        registry_url = cmdp.get("--registry=")
        http_proxy = cmdp.get("--httpproxy=")
        all_tags = bool(cmdp.get("-a") or cmdp.get("--all-tags"))
        no_trunc = cmdp.get("--no-trunc")
        list_tags = cmdp.get("--list-tags")
        limit = cmdp.get("--limit=")
        template = cmdp.get("--format=") or ""
        search_filters = list(cmdp.get("-f=", "CMD_OPT", True))
        search_filters.extend(cmdp.get("--filter=", "CMD_OPT", True))
        expression = cmdp.get("P1")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        self._set_repository(registry_url, index_url, expression, http_proxy)
        Msg().out("Debug: registry URL", registry_url, l=Msg.DBG)
        (dum1, dum2, expression, dum3) = self._split_imagespec(expression)
        self.dockerioapi.search_init(pause)
        v2_auth_token = self.keystore.get(self.dockerioapi.registry_url)
        self.dockerioapi.set_v2_login_token(v2_auth_token)
        if list_tags:
            return self._list_tags(expression)

        return self._search_repositories(expression, pause, no_trunc, limit,
                                         template, search_filters)

    def do_load(self, cmdp):
        """
        load: load an  image saved by docker with 'docker save'
        load [options] <repo/image>
        --input=<image-file>        :load image file saved by docker
        -i <image-file>             :load image file saved by docker
        """
        cmdp.get("--platform=")
        imagefile = cmdp.get("--input=")
        if not imagefile:
            imagefile = cmdp.get("-i=")
            if not imagefile:
                imagefile = '-'
        from_stdin = cmdp.get('-')
        if from_stdin:
            imagefile = '-'
            cmdp.get("-i")
        imagerepo = cmdp.get("P1")
        if imagerepo == '-':
            imagefile = '-'
            imagerepo = cmdp.get("P2")
        if cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR
        if not imagefile:
            Msg().err("Error: must specify filename of docker exported image")
            return self.STATUS_ERROR
        if imagerepo and not self._check_imagerepo(imagerepo):
            return self.STATUS_ERROR
        tag = None
        if imagerepo and ':' in imagerepo:
            (imagerepo, tag) = imagerepo.rsplit(':', 1)
        repos = self.localfileapi.load(imagefile, imagerepo, tag)
        if not repos:
            Msg().err("Error: load failed")
            return self.STATUS_ERROR
        for repo_item in repos:
            Msg().out(repo_item)
        return self.STATUS_OK

    def do_save(self, cmdp):
        """
        save: save an image to file
        save [options] IMAGE
        --output=<image-file>       :save image to file
        -o <image-file>             :save image to file
        """
        cmdp.get("--platform=")
        imagefile = cmdp.get("--output=")
        if not imagefile:
            imagefile = cmdp.get("-o=")
            if not imagefile:
                imagefile = '-'
        from_stdin = cmdp.get('-')
        imagespec_list = cmdp.get("P*")
        if from_stdin:
            del imagespec_list[0]
            imagefile = '-'
            cmdp.get("-o")
        if cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR
        if imagefile != '-':
            if os.path.isdir(imagefile):
                Msg().err("Error: output path is a directory:", imagefile)
                return self.STATUS_ERROR
        imagetag_list = []
        for imagespec in imagespec_list:
            (imagerepo, tag) = self._check_imagespec(imagespec)
            if not imagerepo:
                return self.STATUS_ERROR
            imagetag_list.append((imagerepo, tag))
        if not imagefile:
            Msg().err("Error: must specify filename of image file for output")
            return self.STATUS_ERROR
        if not self.localfileapi.save(imagetag_list, imagefile):
            return self.STATUS_ERROR
        return self.STATUS_OK

    def do_import(self, cmdp):
        """
        import : import image (directory tree) from tar file or stdin
        import <tar-file> <repo/image:tag>
        import - <repo/image:tag>
        --mv                      :if possible move tar-file instead of copy
        --tocontainer             :import to container, no image is created
        --clone                   :import udocker container format with metadata
        --name=<container-name>   :with --tocontainer or --clone to add an alias
        --platform=os/arch        :docker platform
        """
        cmdp.get("-c=", "CMD_OPT", True)
        cmdp.get("--change=", "CMD_OPT", True)
        cmdp.get("--message=") or cmdp.get("-m=")
        move_tarball = cmdp.get("--mv")
        to_container = cmdp.get("--tocontainer")
        name = cmdp.get("--name=")
        platform = cmdp.get("--platform=")
        clone = cmdp.get("--clone")
        from_stdin = cmdp.get('-')
        if from_stdin:
            tarfile = '-'
            imagespec = cmdp.get("P1")
            if imagespec == '-':
                imagespec = cmdp.get("P2")
            move_tarball = False
        else:
            tarfile = cmdp.get("P1")
            imagespec = cmdp.get("P2")
        if cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR
        if not tarfile:
            Msg().err("Error: must specify tar filename")
            return self.STATUS_ERROR
        if to_container or clone:
            if clone:
                container_id = self.localfileapi.import_clone(
                    tarfile, name)
            else:
                (imagerepo, tag) = self._check_imagespec(imagespec,
                                                         "IMPORTED:unknown")
                container_id = self.localfileapi.import_tocontainer(
                    tarfile, imagerepo, tag, name, platform)
            if container_id:
                Msg().out(container_id)
                return self.STATUS_OK
        else:
            (imagerepo, tag) = self._check_imagespec(imagespec)
            if not imagerepo:
                return self.STATUS_ERROR
            if self.localfileapi.import_toimage(tarfile, imagerepo, tag,
                                                move_tarball, platform):
                return self.STATUS_OK
        Msg().err("Error: importing")
        return self.STATUS_ERROR

    def do_export(self, cmdp):
        """
        export : export container (directory tree) to a tar file or stdin
        export -o <tar-file> <container-id>
        export - <container-id>
        -o                         :export to file, instead of stdout
        --clone                    :export in clone (udocker) format
        """
        clone = cmdp.get("--clone")
        output = cmdp.get("--output=") or cmdp.get("-o=")
        legacy_output = cmdp.get("-o")
        if output:
            tarfile = output
            container_id = cmdp.get("P1")
            to_file = True
        elif legacy_output:
            tarfile = cmdp.get("P1")
            container_id = cmdp.get("P2")
            to_file = True
        else:
            tarfile = "-"
            container_id = cmdp.get("P1")
            to_file = False
        if cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR
        container_id = self.localrepo.get_container_id(container_id)
        if not container_id:
            Msg().err("Error: invalid container id", container_id)
            return self.STATUS_ERROR
        if not tarfile:
            Msg().err("Error: invalid output file name", tarfile)
            return self.STATUS_ERROR
        if to_file:
            Msg().out("Info: exporting to file", tarfile)

        cstruct = ContainerStructure(self.localrepo, container_id)
        if clone:
            if cstruct.clone_tofile(tarfile):
                return self.STATUS_OK
        elif cstruct.export_tofile(tarfile):
            return self.STATUS_OK

        Msg().err("Error: exporting")
        return self.STATUS_ERROR

    def do_clone(self, cmdp):
        """
        clone : create a duplicate copy of an existing container
        clone <source-container-id>
        --name=<container-name>    :add an alias to the cloned container
        """
        name = cmdp.get("--name=")
        container_id = cmdp.get("P1")
        if cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR
        container_id = self.localrepo.get_container_id(container_id)
        if not container_id:
            Msg().err("Error: invalid container id", container_id)
            return self.STATUS_ERROR
        if name and self.localrepo.get_container_id(name):
            Msg().err("Error: container name already exists")
            return self.STATUS_ERROR
        Msg().out("Debug: cloning container id:", container_id, l=Msg.DBG)
        clone_id = self.localfileapi.clone_container(container_id, name)
        if clone_id:
            Msg().out(clone_id)
            return self.STATUS_OK

        Msg().err("Error: cloning")
        return self.STATUS_ERROR

    def do_login(self, cmdp):
        """
        login: authenticate into docker repository e.g. dockerhub
        --username=username
        --password=password
        --password-stdin         :read password from stdin
        --registry=<url>         :optional ex. quay.io, public.ecr.aws
        """
        username = cmdp.get("--username=") or cmdp.get("-u=")
        password = cmdp.get("--password=") or cmdp.get("-p=")
        password_stdin = cmdp.get("--password-stdin")
        registry_url = cmdp.get("--registry=")
        server = cmdp.get("P1")
        if cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR
        if server and not registry_url:
            registry_url = str(server)
        self._set_repository(registry_url, None, None, None)
        try:
            if not username:
                username = GET_INPUT("username: ")
            if password_stdin:
                password = sys.stdin.read().strip()
            elif not password:
                password = getpass("password: ")
        except EOFError:
            Msg().err("Error: login needs a terminal or"
                      " --username/--password/--password-stdin")
            return self.STATUS_ERROR
        if password and password == password.upper():
            Msg().out("Warning: password in uppercase", "Caps Lock ?", l=Msg.WAR)

        v2_auth_token = self.dockerioapi.get_v2_login_token(username, password)
        Msg().out("Debug: V2 Auth token", v2_auth_token, l=Msg.DBG)
        if self.keystore.put(self.dockerioapi.registry_url, v2_auth_token, "") == 0:
            Msg().out("Debug: registry URL", self.dockerioapi.registry_url, l=Msg.DBG)
            return self.STATUS_OK

        Msg().err("Error: invalid credentials")
        return self.STATUS_ERROR

    def do_logout(self, cmdp):
        """
        logout: authenticate into docker repository e.g. dockerhub
        -a remove all authentication credentials
        --registry=<url>          ex. https://registry-1.docker.io
        """
        all_credentials = cmdp.get("-a")
        registry_url = cmdp.get("--registry=")
        if cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR
        self._set_repository(registry_url, None, None, None)
        if all_credentials:
            exit_status = self.keystore.erase()
        else:
            exit_status = self.keystore.delete(self.dockerioapi.registry_url)

        if exit_status == self.STATUS_ERROR:
            Msg().err("Error: deleting credentials")

        return exit_status

    def do_pull(self, cmdp):
        """
        pull: download images from docker hub
        pull [options] <repo/image:tag>
        --httpproxy=socks4://user:pass@host:port        :use http proxy
        --httpproxy=socks5://user:pass@host:port        :use http proxy
        --httpproxy=socks4://host:port                  :use http proxy
        --httpproxy=socks5://host:port                  :use http proxy
        --httpproxy=socks4a://user:pass@host:port       :use http proxy
        --httpproxy=socks5h://user:pass@host:port       :use http proxy
        --httpproxy=socks4a://host:port                 :use http proxy
        --httpproxy=socks5h://host:port                 :use http proxy
        --index=https://index.docker.io/v1              :docker index
        --registry=https://registry-1.docker.io         :docker registry
        --platform=os/arch                              :docker platform
        -q, --quiet                                     :suppress verbose output

        Examples:
          pull fedora:latest
          pull quay.io/something/somewhere:latest
        """
        index_url = cmdp.get("--index=")
        registry_url = cmdp.get("--registry=")
        http_proxy = cmdp.get("--httpproxy=")
        platform = cmdp.get("--platform=")
        all_tags = bool(cmdp.get("-a") or cmdp.get("--all-tags"))
        quiet = bool(cmdp.get("-q") or cmdp.get("--quiet"))
        imagespec = cmdp.get("P1")
        (imagerepo, tag) = self._check_imagespec(imagespec)
        if (not imagerepo) or cmdp.missing_options():    # syntax error
            return self.STATUS_ERROR

        name = (imagespec or "").rsplit("/", 1)[-1]
        if not (quiet or all_tags) and ":" not in name and "@" not in name:
            Msg().out("Using default tag:", tag)
        self.dockerioapi.pull_quiet = quiet
        self._set_repository(registry_url, index_url, imagerepo, http_proxy)
        v2_auth_token = self.keystore.get(self.dockerioapi.registry_url)
        self.dockerioapi.set_v2_login_token(v2_auth_token)
        if all_tags:
            return self._pull_all_tags(imagerepo, platform)
        if self.dockerioapi.get(imagerepo, tag, platform):
            return self.STATUS_OK

        Msg().err("Error: no files downloaded")
        return self.STATUS_ERROR

    def _pull_all_tags(self, imagerepo, platform):
        """docker pull --all-tags: pull every tag of the repository"""
        try:
            tags = [str(item) for item in
                    self.dockerioapi.get_tags(imagerepo) or []]
        except (KeyError, TypeError, ValueError) as error:
            Msg().err("Error: listing tags:", str(error))
            return self.STATUS_ERROR
        if not tags:
            Msg().err("Error: no tags found for:", imagerepo)
            return self.STATUS_ERROR
        failed = []
        for tag in tags:
            if not self.dockerioapi.get(imagerepo, tag, platform):
                failed.append(tag)
        if failed:
            Msg().err("Error: tags not downloaded:", " ".join(failed))
            return self.STATUS_ERROR
        Msg().out("Info: tags pulled:", " ".join(tags), l=Msg.INF)
        return self.STATUS_OK

    def do_push(self, cmdp):
        """
        push: upload an image to a docker registry
        push [options] <repo/image:tag>
        --registry=<url>          :registry url e.g. quay.io
        --index=<url>             :docker index url
        --httpproxy=<proxy>       :use http proxy for registry access
        """
        index_url = cmdp.get("--index=")
        registry_url = cmdp.get("--registry=")
        http_proxy = cmdp.get("--httpproxy=")
        cmdp.get("--platform=")
        imagespec = cmdp.get("P1")
        all_tags = bool(cmdp.get("-a") or cmdp.get("--all-tags"))
        (imagerepo, tag) = self._check_imagespec(imagespec)
        if all_tags:
            Msg().err("Error: push --all-tags is not available rootless")
            return self.STATUS_ERROR
        if (not imagerepo) or cmdp.missing_options():    # syntax error
            return self.STATUS_ERROR

        self._set_repository(registry_url, index_url, imagerepo, http_proxy)
        v2_auth_token = self.keystore.get(self.dockerioapi.registry_url)
        self.dockerioapi.set_v2_login_token(v2_auth_token)
        if self.dockerioapi.push(imagerepo, tag):
            Msg().out("Info: image pushed:", imagerepo + ":" + tag, l=Msg.INF)
            return self.STATUS_OK

        Msg().err("Error: pushing image")
        return self.STATUS_ERROR

    def _create(self, imagespec):
        """Auxiliary to create(), performs the creation"""
        if not self.dockerioapi.is_repo_name(imagespec):
            Msg().err("Error: must specify image:tag or repository/image:tag")
            return False
        (imagerepo, tag) = self._check_imagespec(imagespec)
        if imagerepo:
            return ContainerStructure(self.localrepo).create_fromimage(
                imagerepo, tag)
        return False

    NAMES_ADJECTIVES = ("brave", "calm", "eager", "fancy", "gentle",
                        "happy", "jolly", "keen", "lucid", "merry",
                        "noble", "proud", "quick", "quiet", "vivid", "wise")
    NAMES_NOUNS = ("bohr", "curie", "darwin", "euler", "fermi", "gauss",
                   "hopper", "kepler", "lovelace", "noether", "pascal",
                   "ritchie", "shannon", "turing", "volta", "wozniak")

    def _generated_container_name(self):
        """Docker style random container name (adjective_scientist)"""
        for dummy in range(20):
            name = "%s_%s" % (random.choice(self.NAMES_ADJECTIVES),
                              random.choice(self.NAMES_NOUNS))
            if not self.localrepo.get_container_id(name):
                return name
        return "container_" + Unique().imagename()

    def do_create(self, cmdp):
        """
        create: extract image layers and create a container
        create [options]  <repo/image:tag>
        --name=<container-name>    :set or change the name of the container
        --force                    :allow create even if name already exists

        Every docker run option is accepted; the command line is recorded and
        replayed by: start <container-id-or-name>
        """
        holder = _RunOptions()
        self.usage_error = False
        self._get_run_options(cmdp, holder)
        cmdp.get("--pull=", "CMD_OPT", True)     # repeated: last one wins
        cmdp.get("--rm")
        cmdp.get("--health-start-interval=")
        security_error = self._apply_security_options(holder.opt)
        if security_error:
            Msg().err("Error:", security_error)
            return self.STATUS_ERROR
        namespace_error = self._apply_namespaces(holder.opt)
        if namespace_error:
            Msg().err("Error:", namespace_error)
            return self.STATUS_ERROR
        shm_error = self._apply_shm_size(holder.opt)
        if shm_error:
            Msg().err("Error:", shm_error)
            return self.STATUS_ERROR
        mount_error = self._expand_mounts(holder.opt)
        if mount_error:
            Msg().err("Error:", mount_error)
            return self.STATUS_ERROR
        gpus_error = self._gpus_error(holder.opt.get("gpus"))
        if gpus_error:
            Msg().err("Error:", gpus_error)
            return self.STATUS_ERROR
        name = cmdp.get("--name=")
        labels = cmdp.get("--label=", "CMD_OPT", True)
        force = cmdp.get("--force")
        imagespec = cmdp.get("P1")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        if not imagespec:
            self.usage_error = True
            docker_usage_error("create")
            return self.STATUS_ERROR
        if not force:
            if name and self.localrepo.get_container_id(name):
                Msg().err("Error: container name already exists")
                return self.STATUS_ERROR
        container_id = self._create(imagespec)
        if container_id:
            runtime = holder.opt.get("runtime")
            if runtime:
                runtime_error = self._apply_runtime(runtime, container_id)
                if runtime_error:
                    Msg().err("Error:", runtime_error)
                    self.localrepo.del_container(container_id, force=True)
                    return self.STATUS_ERROR
            gpus = holder.opt.get("gpus")
            if gpus:
                gpus_error = self._apply_gpus(gpus, container_id)
                if gpus_error:
                    Msg().err("Error:", gpus_error)
                    self.localrepo.del_container(container_id, force=True)
                    return self.STATUS_ERROR
            mode = ExecutionMode(self.localrepo, container_id).get_mode()
            if holder.opt.get("capdrop") or holder.opt.get("devices"):
                security_error = self._apply_security_options(holder.opt, mode)
                if security_error:
                    Msg().err("Error:", security_error)
                    self.localrepo.del_container(container_id, force=True)
                    return self.STATUS_ERROR
            publish_error = self._apply_publish(holder.opt, mode)
            if publish_error:
                Msg().err("Error:", publish_error)
                self.localrepo.del_container(container_id, force=True)
                return self.STATUS_ERROR
            container_dir = self.localrepo.cd_container(container_id)
            self._save_labels(container_dir,
                              self._labels_with_files(holder.opt) or labels)
            self._write_cidfile(holder.opt.get("cidfile"),
                                container_hex_id(container_id))
            self._save_run_volumes(container_dir, holder.opt.get("vol") or [])
            self._save_run_command(container_dir, holder.opt)
            self._save_run_options(container_dir, holder.opt)
            self._save_gpus(container_dir, holder.opt.get("gpus"))
            self._record_create(container_dir, imagespec, container_id)
            self._write_state(container_dir, "created",
                              ports=holder.opt.get("portsmap") or [])
            if not name:
                name = self._generated_container_name()
            Msg().out(container_hex_id(container_id))
            if name and not self.localrepo.set_container_name(container_id,
                                                              name):
                if not force:
                    Msg().err("Error: invalid container name or wrong format")
                    return self.STATUS_ERROR
            return self.STATUS_OK
        return self.STATUS_ERROR

    CREATE_NAME = "create.json"

    @staticmethod
    def _record_create(container_dir, imagespec, container_id):
        """Remember the create command line so that start can replay it."""
        if not isinstance(container_dir, str):
            return
        argv = list(sys.argv[1:])
        try:
            image_index = argv.index(imagespec)
        except ValueError:
            return
        command_index = None
        for index, token in enumerate(argv):
            if token in ("create", "run"):
                command_index = index
                break
        if command_index is None:
            return
        options = []
        skip_next = False
        for token in argv[command_index + 1:image_index]:
            if skip_next:
                skip_next = False
                continue
            if token in ("--name", "--force", "--pull"):
                skip_next = True
                continue
            if token.startswith(("--name=", "--force", "--pull=")):
                continue
            options.append(token)
        replay = argv[:command_index] + ["run"] + options + [container_id]
        replay.extend(argv[image_index + 1:])
        if "--nobanner" not in replay:
            replay.insert(command_index + 1, "--nobanner")
        try:
            with open(container_dir + "/" + UdockerCLI.CREATE_NAME, "w") as fd:
                json.dump({"argv": replay, "image": imagespec}, fd)
        except (IOError, OSError, ValueError, TypeError):
            pass

    @classmethod
    def _created_argv(cls, container_dir):
        """Replay command line recorded by create, empty when absent."""
        if not isinstance(container_dir, (str, bytes)):
            return []
        try:
            with open(container_dir + "/" + cls.CREATE_NAME, "r") as fd:
                data = json.load(fd)
        except (IOError, OSError, ValueError, TypeError):
            return []
        argv = data.get("argv") if isinstance(data, dict) else None
        return list(argv) if isinstance(argv, list) else []

    def _get_run_options(self, cmdp, exec_engine=None):
        """Read command line options into variables"""
        cmdp.declare_options("-v= -e= -w= -u= -p= -i -t -a -P "
                             "--dns= --dns-search= --volumes-from="
                             " --shm-size=")
        cmd_options = {
            "netcoop": {
                "fl": ("-P", "--publish-all", "--netcoop",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "portsmap": {
                "fl": ("-p=", "--publish=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "novol": {
                "fl": ("--novol=",), "act": "R",
                "p2": "CMD_OPT", "p3": True
            },
            "vol": {
                "fl": ("-v=", "--volume=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "env": {
                "fl": ("-e=", "--env=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "envfile": {
                "fl": ("--env-file=",), "act": 'E',
                "p2": "CMD_OPT", "p3": True
            },
            "user": {
                "fl": ("-u=", "--user=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "cwd": {
                "fl": ("-w=", "--workdir=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "entryp": {
                "fl": ("--entrypoint=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "cpuset": {
                "fl": ("--cpuset-cpus=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "hostauth": {
                "fl": ("--hostauth",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "containerauth": {
                "fl": ("--containerauth",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "nosysdirs": {
                "fl": ("--nosysdirs",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "hostenv": {
                "fl": ("--hostenv",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "bindhome": {
                "fl": ("--bindhome",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "nometa": {
                "fl": ("--nometa",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "dri": {
                "fl": ("--dri",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "volfrom": {
                "fl": ("--volumes-from=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "dns": {
                "fl": ("--dns=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "dnssearch": {
                "fl": ("--dns-search=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "tty": {
                "fl": ("-t", "--tty"), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "interactive": {
                "fl": ("-i", "--interactive"), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "kernel": {
                "fl": ("--kernel=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "devices": {
                "fl": ("--device=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "hostname": {
                "fl": ("-h=", "--hostname="), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "addhost": {
                "fl": ("--add-host=",), "act": 'E',
                "p2": "CMD_OPT", "p3": True
            },
            "labels": {
                "fl": ("--label=",), "act": 'E',
                "p2": "CMD_OPT", "p3": True
            },
            "ulimit": {
                "fl": ("--ulimit=",), "act": 'E',
                "p2": "CMD_OPT", "p3": True
            },
            "shmsize": {
                "fl": ("--shm-size=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "memory": {
                "fl": ("-m=", "--memory="), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "pidslimit": {
                "fl": ("--pids-limit=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "cpus": {
                "fl": ("--cpus=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "cpushares": {
                "fl": ("-c=", "--cpu-shares="), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "stopsignal": {
                "fl": ("--stop-signal=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "stoptimeout": {
                "fl": ("--stop-timeout=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "restart": {
                "fl": ("--restart=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "restartmonitor": {
                "fl": ("--restart-monitor",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "applyupdate": {
                "fl": ("--apply-update",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "healthcmd": {
                "fl": ("--health-cmd=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "healthinterval": {
                "fl": ("--health-interval=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "healthtimeout": {
                "fl": ("--health-timeout=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "healthretries": {
                "fl": ("--health-retries=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "healthstartperiod": {
                "fl": ("--health-start-period=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "nobanner": {
                "fl": ("--nobanner",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "banner": {
                "fl": ("--banner",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "platform": {
                "fl": ("--platform=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "label-file": {
                "fl": ("--label-file=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "expose": {
                "fl": ("--expose=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "cidfile": {
                "fl": ("--cidfile=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "mount": {
                "fl": ("--mount=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "tmpfs": {
                "fl": ("--tmpfs=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "readonly": {
                "fl": ("--read-only",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "capdrop": {
                "fl": ("--cap-drop=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "securityopt": {
                "fl": ("--security-opt=",), "act": "E",
                "p2": "CMD_OPT", "p3": True
            },
            "ipc": {
                "fl": ("--ipc=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "pid": {
                "fl": ("--pid=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "uts": {
                "fl": ("--uts=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "netmode": {
                "fl": ("--network=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "runtime": {
                "fl": ("--runtime=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "gpus": {
                "fl": ("--gpus=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "cpuperiod": {
                "fl": ("--cpu-period=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "cpuquota": {
                "fl": ("--cpu-quota=",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "nohealthcheck": {
                "fl": ("--no-healthcheck",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            },
            "pull": {
                "fl": ("--pull=",), "act": 'R',
                "p2": "CMD_OPT", "p3": False
            },
            "cmd": {
                "fl": ("P+",), "act": "R",
                "p2": "CMD_OPT", "p3": False
            }
        }
        declared = []
        for cmdp_args in cmd_options.values():
            for flag in cmdp_args["fl"]:
                if flag.startswith("--") and flag.endswith("=") and \
                        cmdp_args["p3"]:
                    continue        # repeatable values are read by the loop
                if flag.startswith("-"):
                    declared.append(flag)
        declared.extend(["--name=", "--location=", "--rm", "-d", "--detach",
                         "--restart-monitor", "--health-start-interval="])
        cmdp.declare_options(" ".join(declared))
        for option, cmdp_args in list(cmd_options.items()):
            last_value = None
            for cmdp_fl in cmdp_args["fl"]:
                option_value = cmdp.get(cmdp_fl, cmdp_args["p2"],
                                        cmdp_args["p3"])
                if not exec_engine:
                    continue
                if cmdp_args["act"] == "R":   # action is replace
                    if option_value or last_value is None:
                        exec_engine.opt[option] = option_value
                elif cmdp_args["act"] == "E":   # action is extend
                    exec_engine.opt.setdefault(option, []).extend(
                        option_value)
                last_value = option_value
        if exec_engine:
            exec_engine.opt["nobanner"] = not bool(
                exec_engine.opt.get("banner"))
            unique_ports = []
            for mapping in exec_engine.opt.get("portsmap") or []:
                if mapping not in unique_ports:
                    unique_ports.append(mapping)
            exec_engine.opt["portsmap"] = unique_ports

    def do_run(self, cmdp):
        """
        run: execute a container
        run [options] <container-id-or-name>
        run [options] <repo/image:tag>
        --rm                       :delete container upon exit
        -w, --workdir=/home/userXX :working directory set to /home/userXX
        -u, --user=userXX          :run as userXX
        -u, --user=root            :run as root
        -v, --volume=/data:/mnt    :mount host directory /data in /mnt
        -v, --volume=<name>:/mnt   :mount named volume <name> in /mnt
        -v, --volume=/mnt          :anonymous volume in /mnt (generated name)
        --tmpfs=/run[:opts]        :ephemeral writable directory in /run
        --shm-size=<size>          :size of /dev/shm (2G default in R modes)
        --read-only                :read-only root filesystem (P/F/R modes)
        --cap-drop=<cap>           :drop a Linux capability (repeatable, Rn)
        --security-opt=no-new-privileges :set the no-new-privileges flag
        --ipc=<mode>               :IPC namespace host|private|none|shareable
        --pid=<mode>               :PID namespace host|private (R modes)
        --uts=<mode>               :UTS namespace host|private (R modes)
        --runtime=<name>           :container runtime: runc, crun or nvidia
        --gpus=                     :API exposed devices (e.g. 'all')
        --cpu-period=<us>          :CPU CFS period used with --cpu-quota
        --cpu-quota=<us>           :CPU bandwidth quota between periods
        --novol=/proc              :remove /proc from list of volumes to mount
        -e, --env="MYTAG=xxx"      :set environment variable
        --env-file=<file>          :read environment variables from file
        --hostauth                 :get user account and group from host
        --containerauth            :use container passwd and group directly
        --nosysdirs                :do not bind the host /proc /sys /run /dev
        --nometa                   :ignore container metadata
        --dri                      :bind directories relevant for dri graphics
        --hostenv                  :pass the host environment to the container
        --cpuset-cpus=<1,2,3-4>    :CPUs in which to allow execution
        --name=<container-name>    :set or change the name of the container
        --bindhome                 :bind the home directory into the container
        --kernel=<kernel-id>       :simulate this Linux kernel version
        --device=<path>  :Add a host device to the container (R modes)
        --location=<container-dir> :use container outside the repository
        --banner                   :print the container startup banner
        --entrypoint               :override the container metadata entrypoint
        --platform=os/arch         :pull image for OS and architecture
        --pull=<when>              :when to pull (missing|never|always|reuse)
        --httpproxy=<proxy>        :use http proxy, see udocker pull --help
        -d, --detach               :run in background (all execution modes)
        -i, --interactive          :keep stdin open for attach (-d) or a pipe
        -t, --tty                  :allocate a pseudo terminal
        --dns=<addr>               :set the container DNS server (repeatable)
        --dns-search=<domain>      :set the container DNS search domain
        --volumes-from=<container> :copy volume bindings of a container
        -h, --hostname=<name>       :set the container hostname
        --add-host=<host:ip>       :add a line to the container /etc/hosts
        --label=<key=value>        :set a container label (repeatable)
        --ulimit=<name=soft[:hard]>:set a resource limit (repeatable)
        -m, --memory=<size>        :memory limit (RLIMIT_AS approximation)
        --pids-limit=<n>           :max processes (user namespace + rlimit)
        --cpus=<n>                 :CPU quota in CPUs (best-effort throttle)
        -c, --cpu-shares=<n>       :relative CPU weight (mapped to nice)
        --stop-signal=<signal>     :signal sent by stop (default image value)
        --stop-timeout=<seconds>   :seconds stop waits before killing
        --health-cmd=<command>     :healthcheck command (NONE disables)
        --health-interval=<time>   :healthcheck interval (default 30s)
        --health-timeout=<time>    :healthcheck timeout (default 30s)
        --health-retries=<n>       :failures before unhealthy (default 3)
        --health-start-period=<t>  :grace period before failures count

        Port publishing:
        -p, --publish=<hport:cport>:map container TCP <cport> into <hport>
        --publish=<ip:hport:cport>  :listen on <ip> in F/R/S modes
        -P, --publish-all          :map the exposed ports to random host ports
        A missing host port is allocated. Host ports below 1024 need root and
        are refused; container ports below 1024 need a Pn execution mode. In
        Pn modes publishing is done by PRoot, in Fn/Rn/Sn modes by a userspace
        TCP forwarder (no privileges needed).

        run <container-id-or-name> executes an existing container, previously
        created from an image by using: create <repo/image:tag>

        run <repo/image:tag> always creates a new container from the image.
        If needed the image is pulled. This is slow and may waste storage.
        Using run --name=<container-name> --pull=reuse allows to use existing
        container and only pull/create if the <container-name> does not exist.
        """
        self.container_started = False
        self.usage_error = False
        # _get_run_options declares every run option first, so a space
        # separated value can never be mistaken for a positional argument
        self._get_run_options(cmdp)
        name = cmdp.get("--name=")
        Config.conf['location'] = cmdp.get("--location=")
        delete = cmdp.get("--rm")
        detach = cmdp.get("-d") or cmdp.get("--detach")
        container_or_image = cmdp.get("P1")
        pulls = [value for value in cmdp.get("--pull=", "CMD_OPT", True)
                 if value]
        pull = pulls[-1] if pulls else False
        cmdp.get("--pull")          # if invoked without option
        cmdp.get("--health-start-interval=")
        runtime = cmdp.get("--runtime=")
        gpus = cmdp.get("--gpus=")
        cmdp.get("--index=")        # used in do_pull()
        cmdp.get("--registry=")     # used in do_pull()
        cmdp.get("--httpproxy=")    # used in do_pull()

        if cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR

        gpus_error = self._gpus_error(gpus)
        if gpus_error:
            Msg().err("Error:", gpus_error)
            return self.STATUS_ERROR

        container_id = ""
        if Config.conf['location']:
            pass
        elif not container_or_image:
            self.usage_error = True
            docker_usage_error("run")
            return self.STATUS_ERROR
        else:
            if pull == "reuse" and name:
                container_id = self.localrepo.get_container_id(name)
            created = False
            if not container_id:
                container_id = self.localrepo.get_container_id(container_or_image)
            if not container_id:
                (imagerepo, tag) = self._check_imagespec(container_or_image)
                if (imagerepo and
                        self.localrepo.cd_imagerepo(imagerepo, tag)):
                    container_id = self._create(imagerepo + ":" + tag)
                    created = bool(container_id)
                if pull == "never" and imagerepo and not container_id:
                    Msg().err(
                        "%s: Error response from daemon: No such image: %s"
                        "\n\nRun '%s run --help' for more information" %
                        (PROGRAM_NAME, self._familiar_name(imagerepo, tag),
                         PROGRAM_NAME))
                    return self.STATUS_ERROR
                if pull != "never" and (not container_id or pull == "always"):
                    if imagerepo and not container_id:
                        Msg().err("Unable to find image '%s' locally" %
                                  self._familiar_name(imagerepo, tag))
                    self.do_pull(cmdp)
                    if self.localrepo.cd_imagerepo(imagerepo, tag):
                        container_id = self._create(imagerepo + ":" + tag)
                        created = bool(container_id)
                    if not container_id:
                        Msg().err("Error: image or container not available")
                        return self.STATUS_ERROR
            if created and not name:
                name = self._generated_container_name()
            if name and container_id:
                if not self.localrepo.set_container_name(container_id, name):
                    if pull != "reuse":
                        Msg().err("Error: invalid container name")
                        return self.STATUS_ERROR

        if not container_id and not Config.conf['location']:
            Msg().err("Error: image or container not found:",
                      container_or_image)
            return self.STATUS_ERROR
        if runtime:
            runtime_error = self._apply_runtime(runtime, container_id)
            if runtime_error:
                Msg().err("Error:", runtime_error)
                return self.STATUS_ERROR
        if gpus:
            gpus_error = self._apply_gpus(gpus, container_id)
            if gpus_error:
                Msg().err("Error:", gpus_error)
                return self.STATUS_ERROR
        exec_mode = ExecutionMode(self.localrepo, container_id)
        exec_engine = exec_mode.get_engine()
        if not exec_engine:
            Msg().err("Error: no execution engine for this execmode")
            return self.STATUS_ERROR

        self._get_run_options(cmdp, exec_engine)
        opt = exec_engine.opt
        if not isinstance(opt, dict):
            opt = {}
        security_error = self._apply_security_options(
            opt, exec_mode.get_mode())
        if security_error:
            Msg().err("Error:", security_error)
            return self.STATUS_ERROR
        namespace_error = self._apply_namespaces(opt, exec_mode.get_mode())
        if namespace_error:
            Msg().err("Error:", namespace_error)
            return self.STATUS_ERROR
        network_error = self._apply_network(opt, exec_mode.get_mode())
        if network_error:
            Msg().err("Error:", network_error)
            return self.STATUS_ERROR
        publish_error = self._apply_publish(opt, exec_mode.get_mode())
        if publish_error:
            Msg().err("Error:", publish_error)
            return self.STATUS_ERROR
        shm_error = self._apply_shm_size(opt, exec_mode.get_mode())
        if shm_error:
            Msg().err("Error:", shm_error)
            return self.STATUS_ERROR
        mount_error = self._expand_mounts(opt)
        if mount_error:
            Msg().err("Error:", mount_error)
            return self.STATUS_ERROR
        if opt.get("readonly") and str(exec_mode.get_mode()) == "S1":
            Msg().err("Error: --read-only is not supported in S1;"
                      " use a P, F or R execution mode")
            return self.STATUS_ERROR
        monitor = bool(opt.get("restartmonitor"))
        container_dir = ""
        if not Config.conf['location']:
            container_dir = self.localrepo.cd_container(container_id)
        if monitor and opt.get("applyupdate"):
            # a monitor replaying a saved config applies the saved update
            self._apply_update_limits(opt, container_dir)
        restart_policy = str(opt.get("restart") or "").strip().lower()
        if restart_policy and not self._valid_restart_policy(restart_policy):
            Msg().err("Error: invalid restart policy:", restart_policy)
            return self.STATUS_ERROR
        if delete and restart_policy not in ("", "no"):
            Msg().err("Error: --rm cannot be combined with a restart policy")
            return self.STATUS_ERROR
        memory_error = self._apply_resource_limits(opt)
        if memory_error:
            Msg().err("Error:", memory_error)
            return self.STATUS_ERROR
        if opt.get("cpuset"):
            try:
                cpus = self._parse_cpuset(opt["cpuset"])
                os.sched_setaffinity(0, cpus)
            except (ValueError, OSError, AttributeError) as error:
                Msg().err("Error: cannot set --cpuset-cpus:", str(error))
                return self.STATUS_ERROR
        if opt.get("pids", -1) > 0 and \
                not str(exec_mode.get_mode()).startswith("R"):
            if not self._enter_user_namespace():
                Msg().err("Error: cannot create a user namespace for"
                          " --pids-limit")
                return self.STATUS_ERROR
        saved_environ = dict(os.environ) if monitor else {}
        monitor_argv = list(sys.argv) if monitor else []
        if not self._expand_volumes_from(exec_engine):
            return self.STATUS_ERROR
        if not self._setup_tmpfs(opt, container_dir):
            return self.STATUS_ERROR
        self._write_cidfile(opt.get("cidfile"),
                            container_hex_id(container_id))
        self._save_run_volumes(container_dir, opt.get("vol") or [])
        self._save_run_command(container_dir, opt)
        self._save_run_options(container_dir, opt)
        self._save_gpus(container_dir, gpus)
        self._save_labels(container_dir,
                          self._labels_with_files(opt))
        self._save_stop_config(
            container_dir,
            opt.get("stopsignal") or self._image_stop_signal(container_dir)
            or "SIGTERM",
            opt.get("stoptimeout"))
        health_config = self._health_config(container_dir, opt)
        if health_config:
            supervisor.write_health_config(container_dir, health_config)
        if not self._expand_publish_all(exec_engine, container_id):
            return self.STATUS_ERROR
        if not opt.get("applyupdate") and container_dir:
            self._reset_update_limits(opt, container_dir)
        portsmap = opt.get("portsmap") or []
        if detach:
            return self._run_detached(container_id, container_dir,
                                      container_or_image, exec_mode, delete,
                                      ports=portsmap,
                                      netcoop=bool(opt.get("netcoop")),
                                      interactive=bool(opt.get("interactive")))
        if opt.get("nice") is not None:
            try:
                os.setpriority(os.PRIO_PROCESS, 0, opt["nice"])
            except (AttributeError, OSError) as error:
                Msg().err("Error: cannot apply --cpu-shares:", str(error))
                return self.STATUS_ERROR
        forwarder = self._start_port_forwarder(exec_engine, exec_mode)
        if forwarder is False:
            Msg().err("Error: cannot publish container ports")
            return self.STATUS_ERROR
        self._write_state(container_dir, "running", ports=portsmap)
        if health_config:
            runner = self._healthcheck_runner(container_id, container_dir)
            if runner is not None:
                threading.Thread(
                    target=supervisor.healthcheck_loop,
                    args=(container_dir, runner),
                    kwargs={"topdir": Config.conf['topdir']},
                    daemon=True).start()
        if opt.get("pids", -1) > 0:
            offset = 0
            if not str(exec_mode.get_mode()).startswith("R"):
                # the engine and the monitor threads live in the same
                # user namespace; add them so the container keeps the quota
                offset = len(os.listdir("/proc/self/task")) + 2
            opt.setdefault("ulimit", []).append(
                "nproc=%d" % (opt["pids"] + offset))
        saved_limits = []
        if opt.get("ulimit"):
            try:
                ulimits_util.parse_all(opt["ulimit"])
                if not str(exec_mode.get_mode()).startswith("R"):
                    saved_limits = ulimits_util.apply(opt["ulimit"])
            except ValueError as error:
                Msg().err("Error: invalid --ulimit:", str(error))
                return self.STATUS_ERROR
        self.container_started = True
        if monitor:
            # docker logs --timestamps/--since/--until need per-line times
            supervisor.LogTee(container_dir).start()
        limiter = None
        if opt.get("cpus") and opt["cpus"] < (os.cpu_count() or 1):
            quota_path = ""
            if container_dir:
                quota_path = os.path.join(container_dir,
                                          cpulimit.QUOTA_NAME)
            limiter = cpulimit.CpuLimiter(opt["cpus"], path=quota_path)
            limiter.start()
        try:
            exit_status = exec_engine.run(container_id)
        except BaseException:
            if forwarder:
                forwarder.stop()
            self._write_state(container_dir, "interrupted")
            raise
        finally:
            if limiter is not None:
                limiter.stop()
            ulimits_util.restore(saved_limits)
        engine_code = getattr(exec_engine, "exit_code", 0)
        if engine_code in (126, 127):
            exit_status = engine_code
        elif not isinstance(exit_status, int):
            exit_status = 1
        if forwarder:
            forwarder.stop()
        self._write_state(container_dir, "exited", exitcode=exit_status)
        if delete and not self.localrepo.isprotected_container(container_id):
            self.localrepo.del_container(container_id)
        updated = supervisor.read_update(container_dir).get("restart")
        if (monitor and not delete and
                self._restart_requested(updated or restart_policy,
                                        exit_status, container_dir)):
            Msg().out("Info: restarting container:", container_id, l=Msg.INF)
            time.sleep(1)
            for key in list(os.environ):
                os.environ.pop(key, None)
            os.environ.update(saved_environ)
            cmd = child_argv(self._update_argv(monitor_argv)[1:])
            try:
                os.execv(cmd[0], cmd)
            except (OSError, ValueError):
                pass

        return exit_status

    @staticmethod
    def _update_argv(argv):
        """Mark a replayed monitor command so saved updates are applied"""
        argv = list(argv)
        if "--apply-update" in argv:
            return argv
        try:
            position = argv.index("run") + 1
        except ValueError:
            position = len(argv)
        argv.insert(position, "--apply-update")
        return argv

    def _detach_argv(self, container_id, container_or_image,
                     ports=None, netcoop=False):
        """Build the monitor command line from this invocation"""
        cleaned = []
        skip_next = False
        for arg in list(sys.argv):
            if skip_next:
                skip_next = False
                continue
            if arg in ("-d", "--detach"):
                continue
            if arg.startswith("--detach="):
                continue
            if arg == "--name":
                skip_next = True
                continue
            if arg.startswith("--name="):
                continue
            arg = self._strip_detach_flag(arg)
            if not arg:
                continue
            cleaned.append(arg)
        if not cleaned:
            return []
        rest = cleaned[1:]
        try:
            run_index = rest.index("run")
        except ValueError:
            return []
        if "--nobanner" not in rest:
            rest.insert(run_index + 1, "--nobanner")
        if "--restart-monitor" not in rest:
            rest.insert(run_index + 1, "--restart-monitor")
        # -P was expanded and the missing host ports were allocated by the
        # parent: hand the normalized mappings to the monitor so it does
        # not pick a different set of random ports
        if not netcoop:
            rest = [arg for arg in rest
                    if arg not in ("-P", "--publish-all", "--netcoop")]
            head = rest
            tail = []
            if container_or_image and container_or_image in rest:
                position = rest.index(container_or_image)
                (head, tail) = (rest[:position], rest[position:])
            rest = self._strip_publish_options(head) + tail
            for offset, mapping in enumerate(ports or []):
                rest.insert(run_index + 1 + offset,
                            "--publish=%s" % mapping)
        if container_or_image:
            for position in range(run_index + 1, len(rest)):
                if rest[position] == container_or_image:
                    rest[position] = container_id
                    break
        return rest

    @staticmethod
    def _strip_publish_options(argv):
        """Drop -p/--publish tokens from the replayed option region"""
        cleaned = []
        skip_next = False
        for arg in argv:
            if skip_next:
                skip_next = False
                continue
            if arg in ("-p", "--publish"):
                skip_next = True
                continue
            if arg.startswith("-p=") or arg.startswith("--publish="):
                continue
            cleaned.append(arg)
        return cleaned

    @staticmethod
    def _strip_detach_flag(arg):
        """Drop d from a combined short flag group: -dit -> -it

        The monitor must not detach again, so the detach flag is removed
        even when docker users combine it (-dit, --detach=true).
        """
        if (arg.startswith("-") and not arg.startswith("--") and
                len(arg) > 2 and "=" not in arg and "d" in arg and
                all(char in "aqitdmslDPTV" for char in arg[1:])):
            arg = "-" + arg[1:].replace("d", "")
            return "" if arg == "-" else arg
        return arg

    def _run_detached(self, container_id, container_dir,
                      container_or_image, exec_mode, delete,
                      ports=None, netcoop=False, interactive=False):
        """Start a container in the background under the supervisor"""
        if self.localrepo.iswriteable_container(container_id) != 1:
            Msg().err("Error: container is not writable")
            return self.STATUS_ERROR
        if supervisor.is_running(container_dir):
            Msg().err("Error: container is already running")
            return self.STATUS_ERROR
        supervisor.clear_stopped(container_dir)
        try:
            os.remove(os.path.join(container_dir, "restarts"))
        except OSError:
            pass
        argv = self._detach_argv(container_id, container_or_image,
                                 ports, netcoop)
        if not argv:
            Msg().err("Error: cannot build the supervisor command line")
            return self.STATUS_ERROR
        if not supervisor.spawn(container_id, container_dir, argv,
                                interactive=interactive):
            return self.STATUS_ERROR
        Msg().out(container_hex_id(container_id))
        return self.STATUS_OK

    def _runc_engine(self, container_id):
        """Return the runc engine and its executable for a container"""
        exec_mode = ExecutionMode(self.localrepo, container_id)
        mode = exec_mode.get_mode()
        if not (isinstance(mode, str) and mode.startswith("R")):
            Msg().err("Error: this command requires an Rn execution mode")
            return (None, "")
        engine = exec_mode.get_engine()
        if not engine or not hasattr(engine, "select_runc"):
            Msg().err("Error: runc/crun engine not available")
            return (None, "")
        engine.select_runc()
        return (engine, engine.executable)

    def _is_runc_mode(self, container_id):
        """Is the container configured for an Rn execution mode"""
        mode = ExecutionMode(self.localrepo, container_id).get_mode()
        return isinstance(mode, str) and mode.startswith("R")

    def _healthcheck_runner(self, container_id, container_dir):
        """Healthcheck runner: runc executable for Rn, a callable for P/F/S."""
        if self._is_runc_mode(container_id):
            (dummy, executable) = self._runc_engine(container_id)
            return executable or None
        mode = ExecutionMode(self.localrepo, container_id).get_mode()
        if isinstance(mode, str) and mode[:1] in ("P", "F", "S"):
            return lambda command: self._exec_health_command(
                container_id, container_dir, command)
        return None

    def _exec_health_command(self, container_id, container_dir, command):
        """Run one healthcheck through the P/F exec path, capture output"""
        exec_engine = ExecutionMode(self.localrepo,
                                    container_id).get_engine()
        if not exec_engine:
            return (1, "no execution engine")
        self._apply_recorded_options(exec_engine, container_dir)
        return exec_engine.exec_command(container_id, command,
                                        capture=True)

    def _resolve_container(self, arg, command=""):
        """Resolve a container id or name, print a docker-shaped error"""
        if not arg:
            if command == "port":
                docker_usage_error("port", 1, 2)
            elif command:
                docker_usage_error(command)
            else:
                Msg().err("Error: must specify a container")
            return ""
        container_id = self.localrepo.get_container_id(arg)
        if not container_id:
            docker_daemon_error("No such container: " + str(arg))
        return container_id

    def _stop_container(self, container_id, timeout, stop_signal="SIGTERM"):
        """Stop a container with runc/crun or with the monitor signals"""
        container_dir = self.localrepo.cd_container(container_id)
        if self._is_runc_mode(container_id):
            (dummy, executable) = self._runc_engine(container_id)
            if not executable:
                return self.STATUS_ERROR
            status = supervisor.stop(container_dir, executable, timeout,
                                     Config.conf['topdir'], sig=stop_signal)
        else:
            status = supervisor.stop_monitor(container_dir, timeout,
                                             sig=stop_signal)
        if status != 0:
            Msg().err("Error: cannot stop container")
            return self.STATUS_ERROR
        return self.STATUS_OK

    def do_start(self, cmdp):
        """
        start: start a container that was created with run -d
        start <container-id-or-name>
        -a, --attach               :attach stdout/stderr and wait
        -i, --interactive          :attach stdin too (implies -a)
        --detach-keys=<keys>       :keys to detach when attached
        """
        attach = bool(cmdp.get("-a") or cmdp.get("--attach") or
                      cmdp.get("-i") or cmdp.get("--interactive"))
        interactive = bool(cmdp.get("-i") or cmdp.get("--interactive"))
        detach_keys = cmdp.get("--detach-keys=") or supervisor.DETACH_KEYS
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "start")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        conf = supervisor.read_conf(container_dir)
        if not conf.get("argv"):
            conf["argv"] = self._created_argv(container_dir)
        if not conf.get("argv"):
            Msg().err("Error: container was not started with -d")
            return self.STATUS_ERROR
        if supervisor.read_state(container_dir).get("status") == "paused":
            Msg().err("Error: container is paused;"
                      " unpause it before restarting:", container_id)
            return self.STATUS_ERROR
        if supervisor.is_running(container_dir):
            Msg().err("Error: container is already running")
            return self.STATUS_ERROR
        if self._is_runc_mode(container_id):
            (dummy, executable) = self._runc_engine(container_id)
            if not executable:
                return self.STATUS_ERROR
        log_offset = 0
        if attach:
            try:
                log_offset = os.path.getsize(
                    supervisor.log_path(container_dir))
            except OSError:
                log_offset = 0
        supervisor.clear_stopped(container_dir)
        try:
            os.remove(os.path.join(container_dir, "restarts"))
        except OSError:
            pass
        if not supervisor.spawn(container_id, container_dir,
                                self._update_argv(conf["argv"]),
                                truncate=False,
                                interactive=conf.get("stdin")):
            return self.STATUS_ERROR
        if attach:
            return supervisor.attach(
                container_dir, no_stdin=not interactive,
                detach_keys=detach_keys, offset=log_offset,
                replay_exited=True,
                kill_func=self._signal_container(container_id,
                                                 container_dir))
        Msg().out(container_arg)
        return self.STATUS_OK

    def do_pause(self, cmdp):
        """
        pause: pause all processes of a running container
        pause <container-id-or-name>
        """
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "pause")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        state = supervisor.read_state(container_dir)
        if state.get("status") == "paused":
            Msg().err("Error: container is already paused:", container_id)
            return self.STATUS_ERROR
        if not supervisor.is_running(container_dir):
            Msg().err("Error: container is not running:", container_id)
            return self.STATUS_ERROR
        if not supervisor.pause(container_dir):
            Msg().err("Error: cannot pause container:", container_id)
            return self.STATUS_ERROR
        Msg().out(container_arg)
        return self.STATUS_OK

    def do_unpause(self, cmdp):
        """
        unpause: resume a paused container
        unpause <container-id-or-name>
        """
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "unpause")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        state = supervisor.read_state(container_dir)
        if state.get("status") != "paused":
            Msg().err("Error: container is not paused:", container_id)
            return self.STATUS_ERROR
        if not supervisor.unpause(container_dir):
            Msg().err("Error: cannot unpause container:", container_id)
            return self.STATUS_ERROR
        Msg().out(container_arg)
        return self.STATUS_OK

    def do_stop(self, cmdp):
        """
        stop: stop a running container
        stop [options] <container-id-or-name>
        -t, --time=<seconds>       :seconds to wait before killing (default 10)
        """
        timeout = (cmdp.get("-t=") or cmdp.get("--time=") or
                   cmdp.get("--timeout="))
        signal_opt = cmdp.get("-s=") or cmdp.get("--signal=")
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "stop")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        stop_config = self._stop_config(container_dir)
        timeout = timeout or stop_config.get("timeout") or 10
        stop_signal = signal_opt or stop_config.get("signal") or "SIGTERM"
        if not supervisor.is_running(container_dir):
            Msg().out("Info: container is not running", container_id,
                      l=Msg.INF)
            return self.STATUS_OK
        if supervisor.read_state(container_dir).get("status") == "paused":
            Msg().err("Error: container is paused;"
                      " unpause it before stopping:", container_id)
            return self.STATUS_ERROR
        if self._stop_container(container_id, timeout, stop_signal) != 0:
            return self.STATUS_ERROR
        Msg().out(container_arg)
        return self.STATUS_OK

    def do_restart(self, cmdp):
        """
        restart: stop and start a container created with run -d
        restart [options] <container-id-or-name>
        -t, --time=<seconds>       :seconds to wait before killing (default 10)
        """
        timeout = (cmdp.get("-t=") or cmdp.get("--time=") or
                   cmdp.get("--timeout="))
        signal_opt = cmdp.get("-s=") or cmdp.get("--signal=")
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "restart")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        stop_config = self._stop_config(container_dir)
        timeout = timeout or stop_config.get("timeout") or 10
        stop_signal = signal_opt or stop_config.get("signal") or "SIGTERM"
        conf = supervisor.read_conf(container_dir)
        if not conf.get("argv"):
            Msg().err("Error: container was not started with -d")
            return self.STATUS_ERROR
        if supervisor.read_state(container_dir).get("status") == "paused":
            Msg().err("Error: container is paused;"
                      " unpause it before restarting:", container_id)
            return self.STATUS_ERROR
        if self._is_runc_mode(container_id):
            (dummy, executable) = self._runc_engine(container_id)
            if not executable:
                return self.STATUS_ERROR
        if supervisor.is_running(container_dir):
            if self._stop_container(container_id, timeout,
                                    stop_signal) != 0:
                return self.STATUS_ERROR
        supervisor.clear_stopped(container_dir)
        try:
            os.remove(os.path.join(container_dir, "restarts"))
        except OSError:
            pass
        if not supervisor.spawn(container_id, container_dir,
                                self._update_argv(conf["argv"]),
                                truncate=False,
                                interactive=conf.get("stdin")):
            return self.STATUS_ERROR
        Msg().out(container_arg)
        return self.STATUS_OK

    def do_kill(self, cmdp):
        """
        kill: send a signal to a running container
        kill [options] <container-id-or-name>
        -s, --signal=<signal>      :signal to send (default KILL)
        """
        sig = cmdp.get("-s=") or cmdp.get("--signal=") or "KILL"
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "kill")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        if not supervisor.is_running(container_dir):
            Msg().err("Error: container is not running")
            return self.STATUS_ERROR
        if self._is_runc_mode(container_id):
            (dummy, executable) = self._runc_engine(container_id)
            if not executable:
                return self.STATUS_ERROR
            status = supervisor.kill(container_dir, executable, sig,
                                     Config.conf['topdir'])
        else:
            status = supervisor.signal_monitor(container_dir, sig)
            if (status == 0 and
                    str(sig).upper().replace("SIG", "") in ("KILL", "9")):
                supervisor.wait_stopped(container_dir, 3)
                supervisor.reconcile(container_dir)
        if status != 0:
            Msg().err("Error: cannot signal container")
            return self.STATUS_ERROR
        Msg().out(container_arg)
        return self.STATUS_OK

    @staticmethod
    def _exec_detached(container_dir):
        """Run this exec command in the background, output to the log"""
        argv = [arg for arg in sys.argv[1:]
                if arg not in ("-d", "--detach")]
        logpath = supervisor.log_path(container_dir)
        try:
            logf = open(logpath, "ab")
        except (IOError, OSError) as error:
            Msg().err("Error: cannot open container log:", str(error))
            return UdockerCLI.STATUS_ERROR
        try:
            subprocess.Popen(
                child_argv(argv),
                stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                close_fds=True, start_new_session=True)
        except (OSError, ValueError) as error:
            Msg().err("Error: starting the background exec:", str(error))
            return UdockerCLI.STATUS_ERROR
        finally:
            logf.close()
        return UdockerCLI.STATUS_OK

    @staticmethod
    def _read_env_file(path):
        """KEY=VALUE lines of an env file, blanks and comments skipped"""
        values = []
        try:
            with open(path, "r") as handle:
                lines = handle.readlines()
        except (IOError, OSError) as error:
            Msg().err("Error: reading --env-file:", str(error))
            return values
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            values.append(line)
        return values

    def do_exec(self, cmdp):
        """
        exec: execute a command inside a running container
        exec [options] <container-id-or-name> <command> [args]
        -u, --user=<user>          :run as user or uid[:gid]
        -w, --workdir=<dir>        :working directory in the container
        -e, --env=<VAR=VALUE>      :set environment variable (repeatable)
        -i, --interactive          :keep stdin attached
        -t, --tty                  :allocate a tty
        """
        cmdp.declare_options("-u= -w= -e= -t -i")
        user = cmdp.get("-u=") or cmdp.get("--user=")
        workdir = cmdp.get("-w=") or cmdp.get("--workdir=")
        detach = bool(cmdp.get("-d") or cmdp.get("--detach"))
        env_vars = cmdp.get("-e=", "CMD_OPT", True)
        env_vars.extend(cmdp.get("--env=", "CMD_OPT", True))
        for env_file in cmdp.get("--env-file=", "CMD_OPT", True):
            env_vars.extend(self._read_env_file(env_file))
        tty = bool(cmdp.get("-t") or cmdp.get("--tty"))
        interactive = bool(cmdp.get("-i") or cmdp.get("--interactive"))
        container_arg = cmdp.get("P1")
        command = cmdp.get("P+")
        if not container_arg or not command:
            docker_usage_error("exec", 2)
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg)
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        if detach:
            return self._exec_detached(container_dir)
        if not supervisor.is_running(container_dir):
            Msg().err("Error: container is not running")
            return self.STATUS_ERROR
        exec_mode = ExecutionMode(self.localrepo, container_id)
        mode = exec_mode.get_mode()
        if isinstance(mode, str) and mode.startswith("R"):
            (engine, executable) = self._runc_engine(container_id)
            if not executable:
                return self.STATUS_ERROR
            run_user = ""
            if user:
                run_user = supervisor.resolve_user(container_dir, user)
                if not run_user:
                    Msg().err("Error: user not found in container:", user)
                    return self.STATUS_ERROR
            return supervisor.exec_command(
                container_dir, executable, command, user=run_user,
                workdir=workdir, env_vars=env_vars, tty=tty,
                topdir=Config.conf['topdir'],
                no_new_privs=bool(self._recorded_run_options(container_dir)
                                  .get("nonewprivs")))
        if not (isinstance(mode, str) and mode[:1] in ("P", "F", "S")):
            Msg().err("Error: exec is supported in P, F, R and S modes")
            return self.STATUS_ERROR
        engine = exec_mode.get_engine()
        if not engine:
            Msg().err("Error: no execution engine for this execmode")
            return self.STATUS_ERROR
        self._apply_recorded_options(engine, container_dir)
        engine.opt.setdefault("kernel", "")
        engine.opt.setdefault("netcoop", False)
        engine.opt.setdefault("platform", "")
        engine.opt["tty"] = tty
        engine.opt["interactive"] = interactive
        if user and isinstance(mode, str) and mode[:1] == "S":
            Msg().out("Warning: --user is not supported in S1 mode;",
                      "the command runs as the host user", l=Msg.WAR)
            user = ""
        if user:
            engine.opt["user"] = user
        status = engine.exec_command(container_id, command,
                                     cwd=workdir or "",
                                     env_vars=env_vars)
        if getattr(engine, "exit_code", 0) in (126, 127):
            return engine.exit_code
        return status

    def do_attach(self, cmdp):
        """
        attach: attach to the stdio of a running container
        attach [options] <container-id-or-name>
        --detach-keys=<keys>       :keys to detach (default ctrl-p,ctrl-q)
        --no-stdin                 :do not attach stdin
        --sig-proxy=<true|false>   :forward received signals (default true)

        Output is followed from the container log, stdin is written to the
        container only if it was started with -i (run -d -i ...). The
        detached container must be started with -d. Detach with the key
        sequence; the command returns the container exit code when the
        container stops.
        """
        cmdp.declare_options("--detach-keys= --sig-proxy= --no-stdin")
        detach_keys = cmdp.get("--detach-keys=") or supervisor.DETACH_KEYS
        no_stdin = bool(cmdp.get("--no-stdin"))
        proxy_value = cmdp.get("--sig-proxy=")
        sig_proxy = True
        if proxy_value not in (False, None):
            sig_proxy = str(proxy_value).lower() not in ("false", "0", "no")
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "attach")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        if not container_dir:
            Msg().err("Error: container not found:", container_id)
            return self.STATUS_ERROR
        return supervisor.attach(
            container_dir, no_stdin=no_stdin, detach_keys=detach_keys,
            sig_proxy=sig_proxy,
            kill_func=self._signal_container(container_id, container_dir))

    def _signal_container(self, container_id, container_dir):
        """Build the callback that forwards attach's signals to a container"""
        def _forward(sig):
            if self._is_runc_mode(container_id):
                (dummy, executable) = self._runc_engine(container_id)
                if executable:
                    supervisor.kill(container_dir, executable, sig,
                                    Config.conf['topdir'])
                    return
            supervisor.signal_monitor(container_dir, sig)
        return _forward

    def do_logs(self, cmdp):
        """
        logs: print the stdout/stderr log of a container started with -d
        logs [options] <container-id-or-name>
        -f, --follow               :follow log output
        --tail=<lines>             :number of lines from the end
        --since=<time>             :show logs after this time/duration
        --until=<time>             :show logs before this time/duration
        -t, --timestamps           :prefix each line with its timestamp
        --details                  :accepted for compatibility (no extra data)
        """
        follow = cmdp.get("-f") or cmdp.get("--follow")
        tail = cmdp.get("--tail=")
        since = _parse_time_arg(cmdp.get("--since="))
        until = _parse_time_arg(cmdp.get("--until="))
        timestamps = bool(cmdp.get("-t") or cmdp.get("--timestamps"))
        cmdp.get("--details")
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "logs")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        return supervisor.logs(container_dir, follow, tail, since, until,
                               timestamps)

    def do_wait(self, cmdp):
        """
        wait: wait for a container to stop and print its exit code
        wait [options] <container-id-or-name>
        --timeout=<seconds>        :give up after this timeout
        """
        timeout = cmdp.get("--timeout=")
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "wait")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        supervisor.reconcile(container_dir)
        exitcode = supervisor.wait(container_dir, timeout)
        if exitcode is None:
            Msg().err("Error: timeout waiting for container")
            return self.STATUS_ERROR
        Msg().out(exitcode)
        return self.STATUS_OK

    @staticmethod
    def _prune_args(cmdp, allow_all=True, allow_volumes=True):
        """Parse the flags and --filter values of a prune command

        Docker accepts the flags in any order after the subcommand, so the
        raw command block is scanned instead of the CmdParser getters, which
        stop at the first positional argument. Returns (flags, filters,
        error) and consumes the block.
        """
        tokens = cmdp.command_args()
        cmdp.consume_all()
        flags = set()
        filters = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in ("-f", "--force"):
                flags.add("force")
            elif allow_all and token in ("-a", "--all"):
                flags.add("all")
            elif allow_volumes and token == "--volumes":
                flags.add("volumes")
            elif token == "--filter":
                index += 1
                if index >= len(tokens):
                    return (None, None, "option requires a value: --filter")
                filters.append(tokens[index])
            elif token.startswith("--filter="):
                filters.append(token.split("=", 1)[1])
            elif token == "prune":
                pass        # group subcommand: container prune, image prune
            elif token.startswith("-"):
                return (None, None, "unknown option: %s" % token)
            else:
                return (None, None, "unexpected argument: %s" % token)
            index += 1
        return (flags, filters, "")

    @staticmethod
    def _parse_prune_filters(filters, allow_dangling=False):
        """Map docker prune filters to (until, labels, dangling)

        Raises ValueError with the invalid filter message, so that an
        unsupported filter never silently widens what gets deleted.
        """
        until = None
        labels = []
        dangling = None
        for item in filters or []:
            text = str(item).strip()
            if "=" not in text:
                raise ValueError("invalid filter '%s'" % text)
            (key, value) = text.split("=", 1)
            key = key.strip()
            if key == "until":
                until = _parse_time_arg(value)
                if until is None:
                    raise ValueError("invalid filter 'until=%s'" % value)
            elif key == "label":
                if not value:
                    raise ValueError("invalid filter 'label='")
                if "=" in value:
                    (label_key, label_value) = value.split("=", 1)
                else:
                    (label_key, label_value) = (value, None)
                if not label_key:
                    raise ValueError("invalid filter 'label=%s'" % value)
                labels.append((label_key, label_value))
            elif key == "dangling" and allow_dangling:
                if value not in ("true", "false"):
                    raise ValueError("invalid filter 'dangling=%s'" % value)
                dangling = value == "true"
            else:
                raise ValueError("invalid filter '%s'" % key)
        return (until, labels, dangling)

    def _prune_filters(self, filters, allow_dangling=False):
        """Parse prune filters, print the error and return None on failure"""
        try:
            return self._parse_prune_filters(filters,
                                             allow_dangling=allow_dangling)
        except ValueError as error:
            Msg().err("Error:", str(error))
            return None

    def do_top(self, cmdp):
        """
        top: display the running processes of a container
        top <container-id-or-name> [ps options]
        """
        container_arg = cmdp.get("P1")
        ps_args = cmdp.get("P+")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "top")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        return extras.print_top(container_dir, container_id, ps_args)

    def do_stats(self, cmdp):
        """
        stats: display a resource usage snapshot of containers
        stats [options] [container-id-or-name ...]
        -a, --all                  :show stopped containers too
        --no-stream                :print one snapshot and exit (default)
        --no-trunc                 :do not truncate container ids
        --format=<json|template>   :print each row through the template
        """
        show_all = bool(cmdp.get("-a") or cmdp.get("--all"))
        output_format = cmdp.get("--format=") or ""
        cmdp.get("--no-stream")
        no_trunc = bool(cmdp.get("--no-trunc"))
        names = cmdp.get("P*")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        if not names:
            containers = [(item[0], self.localrepo.cd_container(item[0]))
                          for item in self.localrepo.get_containers_list(False)]
            if not show_all:
                containers = [
                    item for item in containers
                    if supervisor.is_running(item[1])]
        else:
            containers = []
            for name in names:
                container_id = self._resolve_container(name, "stats")
                if not container_id:
                    return self.STATUS_ERROR
                containers.append((container_id,
                                   self.localrepo.cd_container(container_id)))
        return extras.print_stats(containers, output_format, no_trunc)

    def do_diff(self, cmdp):
        """
        diff: inspect changes to a container filesystem
        diff <container-id-or-name>
        """
        container_arg = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "diff")
        if not container_id:
            return self.STATUS_ERROR
        return extras.print_diff(self.localrepo, container_id)

    def do_port(self, cmdp):
        """
        port: list the published ports of a container
        port <container-id-or-name> [private-port[/proto]]
        """
        container_arg = cmdp.get("P1")
        mapping = cmdp.get("P2")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        container_id = self._resolve_container(container_arg, "port")
        if not container_id:
            return self.STATUS_ERROR
        container_dir = self.localrepo.cd_container(container_id)
        return extras.print_ports(container_dir, mapping, container_arg)

    def do_system(self, cmdp):
        """
        system: udocker data management
        system df [--format=json]  :show disk usage
        system prune [-f]          :remove stopped containers and unused images
        system events              :same as events
        """
        if "--help" in sys.argv:
            cmdp.consume_all()
            Msg().out(self.do_system.__doc__)
            return self.STATUS_OK
        cmdp.declare_options("--format= --verbose")
        subcmd = cmdp.get("P1")
        if subcmd == "df":
            output_format = cmdp.get("--format=") or \
                self._argv_option("--format")
            cmdp.get("--verbose")
            if cmdp.missing_options():
                return self.STATUS_ERROR
            return extras.print_system_df(self.localrepo, output_format)
        if subcmd == "prune":
            (flags, filters, error) = self._prune_args(cmdp)
            if error:
                Msg().err("Error:", error)
                return self.STATUS_ERROR
            parsed = self._prune_filters(filters)
            if parsed is None:
                return self.STATUS_ERROR
            (until, labels, dummy) = parsed
            return extras.system_prune(self.localrepo, "all",
                                       "force" in flags,
                                       all_images="all" in flags,
                                       volumes="volumes" in flags,
                                       until=until, labels=labels)
        if not subcmd:
            Msg().err("Error: system requires a subcommand: df, prune")
            return self.STATUS_ERROR
        if cmdp.missing_options():
            return self.STATUS_ERROR
        Msg().err("Error: unknown system subcommand:", subcmd)
        return self.STATUS_ERROR

    def do_image(self, cmdp):
        """
        image: image management
        image prune [-f]           :remove images not used by containers
        """
        if "--help" in sys.argv:
            cmdp.consume_all()
            Msg().out(self.do_image.__doc__)
            return self.STATUS_OK
        subcmd = cmdp.get("P1")
        if subcmd == "prune":
            (flags, filters, error) = self._prune_args(cmdp)
            if error:
                Msg().err("Error:", error)
                return self.STATUS_ERROR
            parsed = self._prune_filters(filters, allow_dangling=True)
            if parsed is None:
                return self.STATUS_ERROR
            (until, labels, dangling) = parsed
            return extras.system_prune(self.localrepo, "images",
                                       "force" in flags,
                                       all_images="all" in flags,
                                       dangling=dangling, until=until,
                                       labels=labels)
        if subcmd in (None, "ls", "list"):
            Msg().err("Error: use 'udocker images' to list images")
            return self.STATUS_ERROR
        if cmdp.missing_options():
            return self.STATUS_ERROR
        Msg().err("Error: unknown image subcommand:", subcmd)
        return self.STATUS_ERROR

    def do_container_prune(self, cmdp):
        """
        container prune: remove all stopped containers
        container prune [-f] [--filter=until=...] [--filter=label=...]
        """
        (flags, filters, error) = self._prune_args(cmdp, allow_volumes=False)
        if error:
            Msg().err("Error:", error)
            return self.STATUS_ERROR
        parsed = self._prune_filters(filters)
        if parsed is None:
            return self.STATUS_ERROR
        (until, labels, dummy) = parsed
        return extras.system_prune(self.localrepo, "containers",
                                   "force" in flags, until=until,
                                   labels=labels)

    def do_prune(self, cmdp):
        """
        prune: remove stopped containers and unused images
        prune [-a] [-f] [--volumes] [--filter=until=...] [--filter=label=...]
        """
        (flags, filters, error) = self._prune_args(cmdp)
        if error:
            Msg().err("Error:", error)
            return self.STATUS_ERROR
        parsed = self._prune_filters(filters)
        if parsed is None:
            return self.STATUS_ERROR
        (until, labels, dummy) = parsed
        return extras.system_prune(self.localrepo, "all", "force" in flags,
                                   all_images="all" in flags,
                                   volumes="volumes" in flags,
                                   until=until, labels=labels)

    NETWORKS = ("host", "none")

    def _network_data(self, name):
        """Docker shaped metadata of a rootless network"""
        if name not in self.NETWORKS:
            return None
        driver = "host" if name == "host" else "null"
        network_id = hashlib.sha256(name.encode()).hexdigest()[:12]
        return {
            "Name": name,
            "Id": network_id,
            "Created": "",
            "Scope": "local",
            "Driver": driver,
            "EnableIPv6": False,
            "IPAM": {"Driver": "default", "Options": {}, "Config": []},
            "Internal": False,
            "Attachable": False,
            "Ingress": False,
            "ConfigFrom": {"Network": ""},
            "ConfigOnly": False,
            "Containers": {},
            "Options": {},
            "Labels": {},
        }

    def do_network(self, cmdp):
        """
        network: manage docker networks (rootless: host and none only)
        -f, --filter filter       :Provide filter values (e.g. 'driver=host')
        -q, --quiet               :Only display network IDs
        network ls [--format=json]     :list the available networks
        network inspect <name> [<name>]:print network metadata
        network create|rm|connect|disconnect :not available without root
        """
        raw = cmdp.get("P*") or []
        subcmd = raw[0] if raw else None
        args = []
        output_format = ""
        filters = []
        quiet = False
        listing = subcmd in ("ls", "list")
        inspecting = subcmd == "inspect"
        page = "network ls" if listing else "network inspect"
        index = 1
        while index < len(raw):
            arg = raw[index]
            name = arg.split("=", 1)[0]
            if arg.startswith("--format="):
                output_format = arg.split("=", 1)[1]
            elif listing and (arg.startswith("--filter=") or
                              arg.startswith("-f=")):
                filters.append(arg.split("=", 1)[1])
            elif listing and arg in ("--filter", "-f") and \
                    index + 1 < len(raw):
                index += 1
                filters.append(raw[index])
            elif listing and arg in ("-q", "--quiet"):
                quiet = True
            elif listing and arg == "--no-trunc":
                pass
            elif listing and arg == "--format" and index + 1 < len(raw):
                index += 1
                output_format = raw[index]
            elif not listing and arg.startswith("-f="):
                output_format = arg.split("=", 1)[1]
            elif not listing and arg in ("--format", "-f") and \
                    index + 1 < len(raw):
                index += 1
                output_format = raw[index]
            elif inspecting and arg in ("-v", "--verbose"):
                pass
            elif not arg.startswith("-"):
                args.append(arg)
            elif listing or inspecting:
                docker_flag_error(page, name)
                return self.STATUS_USAGE
            index += 1
        if subcmd in ("ls", "list"):
            grouped = {}
            for item in filters:
                if "=" not in item:
                    docker_daemon_error("invalid filter '%s'" % item)
                    return self.STATUS_ERROR
                key, value = item.split("=", 1)
                if key not in ("name", "id", "driver", "scope", "type",
                               "label", "dangling") or not value:
                    docker_daemon_error("invalid filter '%s'" % key)
                    return self.STATUS_ERROR
                if key == "dangling" and value not in ("true", "false"):
                    docker_daemon_error("invalid filter 'dangling'")
                    return self.STATUS_ERROR
                if key == "type" and value not in ("builtin", "custom"):
                    docker_daemon_error("invalid filter 'type'")
                    return self.STATUS_ERROR
                grouped.setdefault(key, []).append(value)

            def _matches(network, key, value):
                if key == "name":
                    return value.lower() in network["Name"].lower()
                if key == "id":
                    return network["Id"].startswith(value.lower())
                if key == "driver":
                    return network["Driver"] == value
                if key == "scope":
                    return network["Scope"] == value
                if key == "type":
                    return value == "builtin"
                if key == "dangling":
                    return value == "false"   # stub networks never dangle
                return False                  # stub networks have no labels

            networks = [self._network_data(name)
                        for name in self.NETWORKS]
            networks = [network for network in networks
                        if all(any(_matches(network, key, value)
                                   for value in values)
                               for (key, values) in grouped.items())]
            if quiet:
                for network in networks:
                    Msg().out(network["Id"])
            elif output_format == "json":
                for network in networks:
                    Msg().out(json.dumps(network, sort_keys=True))
            elif output_format and output_format != "table":
                for network in networks:
                    Msg().out(render_template(output_format, network))
            else:
                Msg().out("%-14s %-10s %-10s %s" %
                          ("NETWORK ID", "NAME", "DRIVER", "SCOPE"))
                for network in networks:
                    Msg().out("%-14.14s %-10s %-10s %s" %
                              (network["Id"], network["Name"],
                               network["Driver"], network["Scope"]))
            return self.STATUS_OK
        if subcmd == "inspect":
            if not args:
                Msg().err("Error: network inspect requires a name")
                return self.STATUS_ERROR
            data = []
            for name in args:
                network = self._network_data(name)
                if network is None:
                    Msg().err("Error: no such network:", name)
                    return self.STATUS_ERROR
                data.append(network)
            if output_format and output_format not in ("json", "table"):
                for network in data:
                    Msg().out(render_template(output_format, network))
            else:
                Msg().out(json.dumps(data, sort_keys=True, indent=4))
            return self.STATUS_OK
        if subcmd == "prune":
            if not ("-f" in raw or "--force" in raw):
                Msg().out("WARNING! This will remove all networks not used "
                          "by containers.", l=Msg.INF)
            return self.STATUS_OK
        if subcmd in ("create", "rm", "remove", "connect", "disconnect"):
            Msg().err("Error: network", subcmd, "is not available without"
                      " root/daemon; udocker uses the host network stack")
            return self.STATUS_ERROR
        if not subcmd:
            Msg().err("Error: network requires a subcommand: ls, inspect")
            return self.STATUS_ERROR
        Msg().err("Error: unknown network subcommand:", subcmd)
        return self.STATUS_ERROR

    def do_volume(self, cmdp):
        """
        volume: manage named volumes
        volume create [<name>]          :create a named volume
        volume ls [--format=json]       :list named volumes
        volume inspect <name> [<name>]  :print volume metadata as JSON
        volume rm [-f] <name> [<name>]  :remove named volumes
        volume prune [-f]               :remove volumes not used by containers
        """
        if "--help" in sys.argv:
            cmdp.consume_all()
            Msg().out(self.do_volume.__doc__)
            return self.STATUS_OK
        cmdp.declare_options("--format=")
        subcmd = cmdp.get("P1")
        args = cmdp.get("P*") or []
        listing_format = cmdp.get("--format=") or ""
        args = args[1:]
        force = ("-f" in args) or ("--force" in args)
        all_volumes = ("-a" in args) or ("--all" in args)
        names = [arg for arg in args if not arg.startswith("-")]
        if subcmd == "create":
            return self._volume_create(args)
        if subcmd in ("ls", "list"):
            if not listing_format:
                for arg in args:
                    if arg.startswith("--format="):
                        listing_format = arg.split("=", 1)[1]
                        break
            return self._volume_ls(bool(listing_format) and
                                   "json" in listing_format)
        if subcmd == "inspect":
            return self._volume_inspect(names)
        if subcmd == "rm":
            unknown = self._volume_unknown_option(args, ("-f", "--force"))
            if unknown:
                Msg().err("Error: unknown volume rm option:", unknown)
                return self.STATUS_ERROR
            return self._volume_rm(names, force)
        if subcmd == "prune":
            unknown = self._volume_unknown_option(
                args, ("-f", "--force", "-a", "--all"))
            if unknown:
                Msg().err("Error: unknown volume prune option:", unknown)
                return self.STATUS_ERROR
            return self._volume_prune(force, all_volumes)
        if subcmd == "update":
            Msg().err("Error: volume update needs cluster volumes, "
                      "not available rootless")
            return self.STATUS_ERROR
        if not subcmd:
            Msg().err("Error: volume requires a subcommand:"
                      " create, ls, inspect, rm, prune")
            return self.STATUS_ERROR
        Msg().err("Error: unknown volume subcommand:", subcmd)
        return self.STATUS_ERROR

    @staticmethod
    def _volume_unknown_option(args, allowed):
        """First option a volume subcommand does not take, None otherwise"""
        for arg in args:
            if not arg.startswith("-") or arg == "-":
                continue
            if arg.split("=", 1)[0] in allowed:
                continue
            return arg
        return None

    @staticmethod
    def _volume_label(item):
        """Parse one key=value volume label, None when it is invalid"""
        (key, sep, value) = item.partition("=")
        if not sep or not key:
            Msg().err("Error: invalid label, expected key=value:", item)
            return None
        return (key, value)

    def _volume_create(self, args):
        """Create a named volume, like docker volume create"""
        driver = ""
        labels = {}
        names = []
        index = 0
        while index < len(args):
            arg = args[index]
            if arg in ("-d", "--driver"):
                index += 1
                if index >= len(args):
                    Msg().err("Error: option requires a value:", arg)
                    return self.STATUS_ERROR
                driver = args[index]
            elif arg.startswith("--driver=") or arg.startswith("-d="):
                driver = arg.split("=", 1)[1]
            elif arg == "--label":
                index += 1
                if index >= len(args):
                    Msg().err("Error: option requires a value:", arg)
                    return self.STATUS_ERROR
                label = self._volume_label(args[index])
                if label is None:
                    return self.STATUS_ERROR
                labels[label[0]] = label[1]
            elif arg.startswith("--label="):
                label = self._volume_label(arg.split("=", 1)[1])
                if label is None:
                    return self.STATUS_ERROR
                labels[label[0]] = label[1]
            elif arg.startswith("-"):
                Msg().err("Error: unknown volume create option:", arg)
                return self.STATUS_ERROR
            else:
                names.append(arg)
            index += 1
        if driver and driver != "local":
            Msg().err("Error: only the local volume driver is available:",
                      driver)
            return self.STATUS_ERROR
        if len(names) > 1:
            Msg().err("Error: volume create accepts at most one name")
            return self.STATUS_ERROR
        name = names[0] if names else Unique().imagename()
        if not self.localrepo.volume_name_valid(name):
            Msg().err("Error: invalid volume name:", name)
            return self.STATUS_ERROR
        if not self.localrepo.create_volume(name, labels):
            Msg().err("Error: cannot create volume:", name)
            return self.STATUS_ERROR
        Msg().out(name)
        return self.STATUS_OK

    def _volume_ls(self, as_json=False):
        """List named volumes"""
        volumes = [self.localrepo.get_volume(name)
                   for name in self.localrepo.get_volumes_list()]
        if as_json:
            Msg().out(json.dumps(volumes, sort_keys=True))
            return self.STATUS_OK
        Msg().out("%-10s %s" % ("DRIVER", "VOLUME NAME"))
        for volume in volumes:
            Msg().out("%-10s %s" % (volume["Driver"], volume["Name"]))
        return self.STATUS_OK

    def _volume_inspect(self, names):
        """Print the metadata of named volumes as JSON"""
        if not names:
            Msg().err("Error: volume inspect requires at least one name")
            return self.STATUS_ERROR
        volumes = []
        for name in names:
            volume = self.localrepo.get_volume(name)
            if volume is None:
                Msg().err("Error: no such volume:", name)
                return self.STATUS_ERROR
            volumes.append(volume)
        Msg().out(json.dumps(volumes, indent=4, sort_keys=True))
        return self.STATUS_OK

    def _volume_rm(self, names, force=False):
        """Remove named volumes, refusing volumes still in use"""
        if not names:
            Msg().err("Error: volume rm requires at least one name")
            return self.STATUS_ERROR
        status = self.STATUS_OK
        for name in names:
            if not self.localrepo.is_volume(name):
                Msg().err("Error: no such volume:", name)
                status = self.STATUS_ERROR
                continue
            in_use = self.localrepo.get_volume_containers(name)
            if in_use and not force:
                Msg().err("Error: volume is in use:", name,
                          ",".join(in_use))
                status = self.STATUS_ERROR
                continue
            if not self.localrepo.del_volume(name):
                Msg().err("Error: cannot remove volume:", name)
                status = self.STATUS_ERROR
                continue
            Msg().out(name)
        return status

    def _volume_prune(self, force=False, all_volumes=False):
        """Remove unused volumes, anonymous ones unless --all

        docker keeps the default to anonymous volumes (created by a run
        without a name); named volumes are removed only with --all.
        """
        unused = [name for name in self.localrepo.get_volumes_list()
                  if not self.localrepo.get_volume_containers(name) and
                  (all_volumes or
                   self.localrepo.is_anonymous_volume(name))]
        if not unused:
            Msg().out("Total reclaimed space: 0B")
            return self.STATUS_OK
        what = ("all local volumes" if all_volumes
                else "anonymous local volumes")
        if not force:
            answer = extras._confirm(                        # pylint: disable=protected-access
                "WARNING! This will remove %s not used by at least one "
                "container. Are you sure you want to continue? [y/N] "
                % what)
            if answer is None:
                Msg().err("Error: prune requires -f when stdin is not a "
                          "terminal (use -f)")
                return self.STATUS_ERROR
            if not answer:
                Msg().out("Aborted")
                return self.STATUS_OK
        (reclaimed, failures) = extras.prune_volumes(self.localrepo, unused)
        Msg().out("Total reclaimed space: %s" % extras.format_size(reclaimed))
        if failures:
            return self.STATUS_ERROR
        return self.STATUS_OK

    def do_compose(self, cmdp):
        """compose: run a multi-container project (see: udocker compose help)"""
        return compose.do_compose(self, cmdp)

    def _image_id(self):
        """Docker image id of the image selected with cd_imagerepo()"""
        manifest = self.localrepo.load_json("manifest")
        if isinstance(manifest, dict):
            config = manifest.get("config")
            if isinstance(config, dict) and config.get("digest"):
                return str(config["digest"])
            layers = manifest.get("layers")
            if isinstance(layers, list) and layers:
                last = layers[-1]
                if isinstance(last, dict) and last.get("digest"):
                    return str(last["digest"])
        ancestry = self.localrepo.load_json("ancestry")
        if isinstance(ancestry, list) and ancestry:
            return str(ancestry[-1])
        return ""

    def _filter_image_rows(self, rows, filters):
        """docker images --filter: dangling=true|false and reference=glob"""
        selected = []
        for row in rows:
            dangling = not row["repository"] or row["repository"] == "<none>"
            keep = True
            for item in filters:
                key, separator, value = str(item).partition("=")
                if not separator:
                    continue
                key = key.strip().lower()
                value = value.strip()
                if key == "dangling":
                    if (value.lower() in ("true", "1")) != dangling:
                        keep = False
                elif key == "reference":
                    spec = "%s:%s" % (row["repository"] or "<none>",
                                      row["tag"] or "<none>")
                    if not fnmatch.fnmatch(spec, value):
                        keep = False
            if keep:
                selected.append(row)
        return selected

    def _image_row(self, imagerepo, tag, no_trunc=False):
        """Docker style row of one image tag"""
        self.localrepo.cd_imagerepo(imagerepo, tag)
        layers_list = self.localrepo.get_layers(imagerepo, tag)
        size = 0
        for (dummy, layer_size) in layers_list:
            size += layer_size
        container_json = None
        attrs = self.localrepo.get_image_attributes()
        if isinstance(attrs, (list, tuple)) and attrs:
            container_json = attrs[0]
        created = ""
        if isinstance(container_json, dict):
            created = container_json.get("created", "") or ""
        short_id = self._image_id()
        if not short_id:
            for (layer_path, dummy) in layers_list:
                short_id = os.path.basename(str(layer_path))
                if short_id.endswith(".layer"):
                    short_id = short_id[:-len(".layer")]
                if short_id:
                    break
        if short_id.startswith("sha256:"):
            short_id = short_id[len("sha256:"):]
        created_at = ""
        created_epoch = _parse_timestamp(created)
        if created_epoch is not None:
            created_at = time.strftime(
                "%Y-%m-%d %H:%M:%S +0000 UTC", time.gmtime(created_epoch))
        digest = self.localrepo.get_image_digest(imagerepo, tag)
        if not isinstance(digest, str) or not digest:
            digest = "<none>"
        return {
            "repository": imagerepo,
            "tag": tag,
            "digest": digest,
            "image_id": short_id if no_trunc else short_id[:12],
            "full_id": short_id,
            "created": _relative_time(created) if created else "N/A",
            "created_at": created_at,
            "size": size,
        }

    @staticmethod
    def _image_record(row):
        """Docker images --format json record of one image"""
        return {
            "Containers": "N/A",
            "CreatedAt": row.get("created_at", ""),
            "CreatedSince": row.get("created", ""),
            "Digest": row.get("digest", "<none>"),
            "ID": row.get("full_id", ""),
            "Repository": row.get("repository", ""),
            "SharedSize": "N/A",
            "Size": extras.format_size(row.get("size", 0)),
            "Tag": row.get("tag", ""),
            "UniqueSize": "N/A",
            "VirtualSize": extras.format_size(row.get("size", 0)),
        }

    def do_images(self, cmdp):
        """
        images: list container images
        images [options]
        -q, --quiet                :only display image ids
        -l                         :long format (udocker)
        -p                         :print platform (udocker)
        -a, --all                  :accepted for compatibility
        --no-trunc                 :don't truncate the image id
        --digests                  :Show digests
        --format=json              :print the image list as JSON
        """
        output_format = cmdp.get("--format=") or ""
        image_filters = list(cmdp.get("-f=", "CMD_OPT", True))
        image_filters.extend(cmdp.get("--filter=", "CMD_OPT", True))
        quiet = bool(cmdp.get("-q") or cmdp.get("--quiet"))
        verbose = cmdp.get("-l")
        print_platform = cmdp.get("-p")
        no_trunc = bool(cmdp.get("--no-trunc"))
        show_digests = bool(cmdp.get("--digests"))
        dummy = cmdp.get("-a")
        dummy = cmdp.get("--all")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        images_list = self.localrepo.get_imagerepos()

        if output_format == "json":
            for (imagerepo, tag) in images_list:
                row = self._image_row(imagerepo, tag, no_trunc)
                Msg().out(json.dumps(self._image_record(row),
                                     sort_keys=True))
            return self.STATUS_OK

        if output_format.startswith("table") and \
                output_format.strip() != "table":
            records = [self._image_record(self._image_row(imagerepo, tag,
                                                          no_trunc))
                       for (imagerepo, tag) in images_list]
            Msg().out(render_table(output_format, records))
            return self.STATUS_OK

        if output_format and output_format != "table":
            for (imagerepo, tag) in images_list:
                row = self._image_row(imagerepo, tag, no_trunc)
                Msg().out(render_template(output_format,
                                          self._image_record(row)))
            return self.STATUS_OK

        if verbose or print_platform:
            Msg().out("REPOSITORY", l=Msg.INF)
            for (imagerepo, tag) in images_list:
                prot = (".", "P")[
                    self.localrepo.isprotected_imagerepo(imagerepo, tag)]
                imagerepo_dir = self.localrepo.cd_imagerepo(imagerepo, tag)

                if print_platform:
                    platform = self.localrepo.get_image_platform_fmt()
                    Msg().out("%-18.18s %c %s" %
                              (platform, prot, imagerepo + ":" + tag))
                else:
                    Msg().out("%s    %c" % (imagerepo + ":" + tag, prot))

                if verbose:
                    Msg().out(" %s" % (imagerepo_dir))
                    layers_list = self.localrepo.get_layers(imagerepo, tag)
                    if layers_list:
                        for (layer_name, size) in layers_list:
                            file_size = size / (1024 * 1024)
                            if not file_size and size:
                                file_size = 1
                            Msg().out("    %s (%d MB)" %
                                      (layer_name.replace(imagerepo_dir, ""),
                                       file_size))
            return self.STATUS_OK

        rows = [self._image_row(imagerepo, tag, no_trunc)
                for (imagerepo, tag) in images_list]
        if image_filters:
            rows = self._filter_image_rows(rows, image_filters)
        if quiet:
            for row in rows:
                Msg().out(row["full_id"])
            return self.STATUS_OK
        if show_digests:
            Msg().out("%-30s %-20s %-71s %-12s %-20s %s" %
                      ("REPOSITORY", "TAG", "DIGEST", "IMAGE ID",
                       "CREATED", "SIZE"))
        else:
            Msg().out("%-30s %-20s %-12s %-20s %s" %
                      ("REPOSITORY", "TAG", "IMAGE ID", "CREATED", "SIZE"))
        for row in rows:
            if show_digests:
                Msg().out("%-30s %-20s %-71s %-12s %-20s %s" % (
                    row["repository"] or "<none>", row["tag"] or "<none>",
                    row["digest"], row["image_id"] or "<none>",
                    row["created"], extras.format_size(row["size"])))
            else:
                Msg().out("%-30s %-20s %-12s %-20s %s" % (
                    row["repository"] or "<none>", row["tag"] or "<none>",
                    row["image_id"] or "<none>", row["created"],
                    extras.format_size(row["size"])))
        return self.STATUS_OK

    def do_ps(self, cmdp):
        """
        ps: list containers
        -a, --all                  :show all containers (default: running)
        -q, --quiet                :only display container ids
        -f, --filter=<key=value>   :filter by status, name, id or ancestor
        -s                         :show the container size
        --no-trunc                 :don't truncate output
        -m                         :print execution mode (udocker)
        -p                         :print platform (udocker)
        --format=json              :print the container list as JSON
        """
        filters = list(cmdp.get("-f=", "CMD_OPT", True))
        filters.extend(cmdp.get("--filter=", "CMD_OPT", True))
        output_format = cmdp.get("--format=") or ""
        show_all = bool(cmdp.get("-a") or cmdp.get("--all"))
        quiet = bool(cmdp.get("-q") or cmdp.get("--quiet"))
        no_trunc = bool(cmdp.get("--no-trunc"))
        print_mode = cmdp.get("-m")
        print_size = cmdp.get("-s") or cmdp.get("--size")
        print_platform = cmdp.get("-p")
        last_count = cmdp.get("-n=") or cmdp.get("--last=")
        latest = bool(cmdp.get("-l") or cmdp.get("--latest"))
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR

        containers = []
        for (container_id, image, names) in \
                self.localrepo.get_containers_list(False):
            container_dir = self.localrepo.cd_container(container_id) or ""
            supervisor.reconcile(container_dir)
            if isinstance(names, (list, tuple)):
                names = ",".join(names)
            status = self._container_status(container_dir)
            if isinstance(container_dir, (str, bytes)):
                try:
                    created_epoch = os.path.getmtime(
                        container_dir + "/container.json")
                except (IOError, OSError, TypeError):
                    created_epoch = 0.0
            else:
                created_epoch = 0.0
            health = supervisor.health_status(container_dir)
            health_state = str(health.get("Status") or "")
            docker_status = _docker_status(container_dir, status)
            if health_state in ("healthy", "unhealthy") and \
                    status == "Running":
                docker_status += " (%s)" % health_state
            containers.append({
                "container_id": container_id,
                "hex_id": container_hex_id(container_id),
                "name": names,
                "image": image,
                "mode": ExecutionMode(self.localrepo,
                                      container_id).get_mode(),
                "protected": bool(self.localrepo.isprotected_container(
                    container_id)),
                "writable": self.localrepo.iswriteable_container(container_id),
                "size": self.localrepo.get_size(container_id),
                "platform": ContainerStructure(
                    self.localrepo,
                    container_id).get_container_platform_fmt(),
                "status": status,
                "docker_status": docker_status,
                "health": health_state,
                "command": _container_command(container_dir, no_trunc),
                "created": (_human_duration(time.time() - created_epoch) +
                            " ago" if created_epoch else ""),
                "created_epoch": created_epoch,
                "ports": _docker_ports(_read_state(container_dir).get("ports")),
                "labels": _container_labels(container_dir),
            })

        status_filter = [item.split("=", 1)[1] for item in filters
                         if item.startswith("status=")]
        selected = []
        for container in containers:
            if (not show_all and not status_filter and
                    container["status"] not in ("Running", "Paused")):
                continue
            if filters and not _filter_match(container, filters):
                continue
            selected.append(container)
        selected.sort(key=lambda item: item.get("created_epoch", 0),
                      reverse=True)
        if latest:
            selected = selected[:1]
        elif last_count:
            try:
                selected = selected[:max(int(last_count), 0)]
            except (TypeError, ValueError):
                Msg().err("Error: invalid --last value:", last_count)
                return self.STATUS_ERROR

        if output_format == "json":
            for container in selected:
                Msg().out(json.dumps(self._ps_record(container),
                                     sort_keys=True))
            return self.STATUS_OK

        if output_format.startswith("table") and \
                output_format.strip() != "table":
            Msg().out(render_table(
                output_format,
                [self._ps_record(container, short=not no_trunc)
                 for container in selected]))
            return self.STATUS_OK

        if output_format and output_format != "table":
            for container in selected:
                Msg().out(render_template(
                    output_format,
                    self._ps_record(container, short=not no_trunc)))
            return self.STATUS_OK

        if quiet:
            for container in selected:
                Msg().out(container_short_id(container["container_id"],
                                             no_trunc))
            return self.STATUS_OK

        if print_mode or print_platform:
            # legacy udocker table, kept for the native flags
            mod_h = size_h = plat_h = ""
            mod_l = size_l = plat_l = "%0s"
            if print_mode:
                mod_h = "MOD "
                mod_l = "%2.2s "
            if print_size:
                size_h = "SIZE "
                size_l = "%5.5s "
            if print_platform:
                plat_h = "PLATFORM           "
                plat_l = "%-18.18s "
            fmt = ("%-36.36s %c %c " + mod_h + size_h + plat_h +
                   "%-12.12s %-18s %-20.20s")
            Msg().out(fmt % ("CONTAINER ID", 'P', 'M', "STATUS", "NAMES",
                             "IMAGE"))
            fmt = ("%-36.36s %c %c " + mod_l + size_l + plat_l +
                   "%-12.100s %-18.100s %-20.100s")
            for container in selected:
                line = [''] * 9
                line[0] = container_short_id(container["container_id"],
                                             no_trunc)
                line[1] = ('.', 'P')[container["protected"]]
                line[2] = ('R', 'W', 'N', 'D')[container["writable"]]
                line[3] = container["mode"] if print_mode else ""
                line[4] = container["size"] if print_size else ""
                line[5] = container["platform"] if print_platform else ""
                line[6] = container["status"]
                line[7] = container["name"]
                line[8] = container["image"]
                Msg().out(fmt % tuple(line))
            return self.STATUS_OK

        # docker ps table
        header = ("CONTAINER ID", "IMAGE", "COMMAND", "CREATED", "STATUS",
                  "PORTS", "NAMES")
        fmt = "%-14s %-24s %-22s %-20s %-22s %-24s %s"
        if print_size:
            fmt += "   %10s"
            header = header + ("SIZE",)
        Msg().out(fmt % header)
        for container in selected:
            container_id = container_short_id(container["container_id"],
                                              no_trunc)
            size = container["size"]
            if not size or size < 0:
                size = 0
            line = (container_id, container["image"] or "<none>",
                    container["command"], container["created"],
                    container["docker_status"], container["ports"],
                    container["name"])
            if print_size:
                line = line + (extras.format_size(size * 1024 * 1024),)
            Msg().out(fmt % line)
        return self.STATUS_OK

    def do_rm(self, cmdp):
        """
        rm: delete a container
        rm <container_id>
        -f, --force                 :force removal
        -v, --volumes               :accepted (named and anonymous volumes
                                    are kept; clean them with volume prune)
        --link                      :accepted for compatibility
        """
        force = cmdp.get("-f") or cmdp.get("--force")
        cmdp.get("-v")
        cmdp.get("--volumes")
        cmdp.get("--link")
        container_id_list = cmdp.get("P*")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        if not container_id_list:
            docker_usage_error("rm")
            return self.STATUS_ERROR

        exit_status = self.STATUS_OK
        for argument in cmdp.get("P*"):
            container_id = self.localrepo.get_container_id(argument)
            if not container_id:
                docker_daemon_error("No such container: " + str(argument))
                exit_status = self.STATUS_ERROR
                continue

            if self.localrepo.isprotected_container(container_id):
                Msg().err("Error: container is protected")
                exit_status = self.STATUS_ERROR
                continue

            container_dir = self.localrepo.cd_container(container_id)
            supervisor.reconcile(container_dir)
            if supervisor.is_running(container_dir):
                if not force:
                    Msg().err("Error: container is running, use -f to stop it")
                    exit_status = self.STATUS_ERROR
                    continue
                if self._stop_container(container_id, 10) != self.STATUS_OK:
                    Msg().err("Error: cannot stop container:", argument)
                    exit_status = self.STATUS_ERROR
                    continue

            if not self.localrepo.del_container(container_id, force):
                Msg().err("Error: deleting container")
                exit_status = self.STATUS_ERROR
            else:
                Msg().out(argument)

        return exit_status

    def do_tag(self, cmdp):
        """
        tag: create a new tag for a given image
        tag <source repo/image:tag> <target repo/image:tag>
        """
        source_imagespec = str(cmdp.get("P1"))
        target_imagespec = str(cmdp.get("P2"))
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR

        (tgt_imagerepo, tgt_tag) = self._check_imagespec(target_imagespec)
        if not (tgt_imagerepo and tgt_tag):
            Msg().err("Error: target name is invalid")
            return self.STATUS_ERROR

        if self.localrepo.cd_imagerepo(tgt_imagerepo, tgt_tag):
            Msg().err("Error: target already exists")
            return self.STATUS_ERROR

        (src_imagerepo, src_tag) = self._check_imagespec(source_imagespec)
        if not self.localrepo.cd_imagerepo(src_imagerepo, src_tag):
            Msg().err("Error: source does not exist")
            return self.STATUS_ERROR

        if self.localrepo.isprotected_imagerepo(src_imagerepo, src_tag):
            Msg().err("Error: source repository is protected")
            return self.STATUS_ERROR

        if not self.localrepo.tag(src_imagerepo, src_tag, tgt_imagerepo, tgt_tag):
            Msg().err("Error: creation of new image tag failed")
            return self.STATUS_ERROR

        return self.STATUS_OK

    def do_rmi(self, cmdp):
        """
        rmi: delete an image in the local repository
        rmi [options] <repo/image:tag ...>
        -f, --force                 :force removal
        --no-prune                  :accepted (nothing is pruned)
        """
        force = cmdp.get("-f") or cmdp.get("--force")
        cmdp.get("--no-prune")
        cmdp.get("--platform=")
        imagespec_list = [str(item) for item in cmdp.get("P*") or []]
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        if not imagespec_list:
            docker_usage_error("rmi")
            return self.STATUS_ERROR
        exit_status = self.STATUS_OK
        for imagespec in imagespec_list:
            if self._rmi_one(imagespec, force) != self.STATUS_OK:
                exit_status = self.STATUS_ERROR
        return exit_status

    def _rmi_one(self, imagespec, force):
        """Remove one image tag, return the command status"""
        (imagerepo, tag) = self._check_imagespec(imagespec)
        if not imagerepo:
            return self.STATUS_ERROR

        if not self.localrepo.cd_imagerepo(imagerepo, tag):
            docker_daemon_error("No such image: " +
                                self._familiar_name(imagespec))
            return self.STATUS_ERROR

        if self.localrepo.isprotected_imagerepo(imagerepo, tag):
            Msg().err("Error: image repository is protected")
            return self.STATUS_ERROR

        Msg().out("Info: deleting image:", imagespec, l=Msg.INF)
        if not self.localrepo.del_imagerepo(imagerepo, tag, force):
            Msg().err("Error: deleting image")
            return self.STATUS_ERROR

        return self.STATUS_OK

    def do_commit(self, cmdp):
        """
        commit: create a new image from a container
        commit [options] <container-id-or-name> <repo/image:tag>
        -m, --message=<text>       :commit message
        -a, --author=<text>        :author name
        """
        message = cmdp.get("-m=") or cmdp.get("--message=") or None
        author = cmdp.get("-a=") or cmdp.get("--author=") or None
        cmdp.get("-c=", "CMD_OPT", True)
        cmdp.get("--change=", "CMD_OPT", True)
        cmdp.get("--pause")
        cmdp.get("--no-pause")
        container_or_name = cmdp.get("P1")
        imagespec = cmdp.get("P2")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        if not (container_or_name and imagespec):
            Msg().err("Error: must specify container and repo/image:tag")
            return self.STATUS_ERROR

        container_id = self.localrepo.get_container_id(container_or_name)
        if not container_id:
            docker_daemon_error("No such container: " +
                                str(container_or_name))
            return self.STATUS_ERROR

        (imagerepo, tag) = self._check_imagespec(imagespec)
        if not imagerepo:
            return self.STATUS_ERROR
        if self.localrepo.cd_imagerepo(imagerepo, tag):
            if self.localrepo.isprotected_imagerepo(imagerepo, tag):
                Msg().err("Error: image repository is protected")
                return self.STATUS_ERROR
            self.localrepo.del_imagerepo(imagerepo, tag, force=True)

        builder = ContainerBuilder(self.localrepo, container_id)
        if not builder.commit(imagerepo, tag, message=message, author=author):
            Msg().err("Error: committing container")
            return self.STATUS_ERROR

        image_id = builder.container_json.get("id") or ""
        if not image_id and self.localrepo.cd_imagerepo(imagerepo, tag):
            (image_json, dummy) = self.localrepo.get_image_attributes()
            image_id = (image_json or {}).get("id") or ""
        if not image_id:
            Msg().err("Error: committing container")
            return self.STATUS_ERROR
        if image_id.startswith("sha256:"):
            image_id = image_id[len("sha256:"):]
        Msg().out("sha256:" + image_id)
        return self.STATUS_OK

    def do_history(self, cmdp):
        """
        history: show the layers of an image
        history <repo/image:tag>
        --no-trunc                 :do not truncate layer ids
        """
        imagespec = cmdp.get("P1")
        no_trunc = cmdp.get("--no-trunc")
        output_format = cmdp.get("--format=") or ""
        quiet = bool(cmdp.get("-q") or cmdp.get("--quiet"))
        cmdp.get("-H")
        cmdp.get("--human")
        cmdp.get("--platform=")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        (imagerepo, tag) = self._check_imagespec(imagespec)
        if not imagerepo:
            return self.STATUS_ERROR
        if not self.localrepo.cd_imagerepo(imagerepo, tag):
            Msg().err("Error: image not found:", imagespec)
            return self.STATUS_ERROR

        ancestry = self.localrepo.load_json("ancestry") or []
        (container_json, dummy) = self.localrepo.get_image_attributes()
        created = ""
        comment = ""
        if container_json:
            created = container_json.get("created", "") or ""
            comment = container_json.get("comment", "") or ""

        layers = self.localrepo.get_layers(imagerepo, tag)
        layers_map = {}
        for (layer_path, layer_size) in layers:
            layer_name = os.path.basename(layer_path)
            if layer_name.endswith(".layer"):
                layer_name = layer_name[:-len(".layer")]
            layers_map[layer_name] = layer_size

        layer_ids = [layer_id for layer_id in reversed(ancestry)
                     if layer_id in layers_map]
        if not layer_ids:
            layer_ids = list(layers_map)

        if quiet:
            for layer_id in layer_ids:
                Msg().out(layer_id if no_trunc else layer_id[:24])
            return self.STATUS_OK
        if output_format == "json":
            for position, layer_id in enumerate(layer_ids):
                Msg().out(json.dumps({
                    "Id": layer_id,
                    "CreatedSince": "",
                    "CreatedAt": created if position == 0 else "",
                    "Size": "%d MB" % (layers_map.get(layer_id, 0) //
                                       (1024 * 1024)),
                    "Comment": comment if position == 0 else "",
                }, sort_keys=True))
            return self.STATUS_OK
        Msg().out("%-24s %-10s %-12s %s" %
                  ("LAYER ID", "SIZE", "CREATED", "COMMENT"))
        for position, layer_id in enumerate(layer_ids):
            size_mb = layers_map.get(layer_id, 0) / (1024 * 1024)
            layer_disp = layer_id if no_trunc else layer_id[:24]
            created_row = created if position == 0 else ""
            comment_row = comment if position == 0 else ""
            Msg().out("%-24.24s %-10s %-12s %s" %
                      (layer_disp, "%d MB" % size_mb,
                       created_row[:12], comment_row))
        return self.STATUS_OK

    def do_cp(self, cmdp):
        """
        cp: copy files between the host and a container
        cp <container-id-or-name>:<path> <host-path>
        cp <host-path> <container-id-or-name>:<path>
        """
        cmdp.get("-a")
        cmdp.get("--archive")
        cmdp.get("-L")
        cmdp.get("--follow-link")
        cmdp.get("-q")
        cmdp.get("--quiet")
        src = cmdp.get("P1")
        dst = cmdp.get("P2")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        if not (src and dst):
            Msg().err("Error: must specify source and destination")
            return self.STATUS_ERROR

        (src_cid, src_path) = self._parse_cp_arg(src)
        (dst_cid, dst_path) = self._parse_cp_arg(dst)
        if bool(src_cid) == bool(dst_cid):
            Msg().err("Error: one of source or destination must be a container")
            return self.STATUS_ERROR

        if src_cid:
            container_dir = self.localrepo.cd_container(src_cid)
            if not container_dir:
                Msg().err("Error: container not found:", src_cid)
                return self.STATUS_ERROR
            source = self._container_realpath(container_dir + "/ROOT",
                                              src_path, False)
            if not source or not os.path.lexists(source):
                Msg().err("Error: source path not found in container:", src_path)
                return self.STATUS_ERROR
            dest_is_dir = dst.endswith("/") or os.path.isdir(dst)
            target = dst
            if dest_is_dir:
                target = os.path.join(dst,
                                      os.path.basename(source.rstrip("/")))
            if not self._copy_path(source, target):
                Msg().err("Error: copying from container:", src)
                return self.STATUS_ERROR
            return self.STATUS_OK

        container_dir = self.localrepo.cd_container(dst_cid)
        if not container_dir:
            Msg().err("Error: container not found:", dst_cid)
            return self.STATUS_ERROR
        if not os.path.lexists(src):
            Msg().err("Error: source path not found:", src)
            return self.STATUS_ERROR
        target = self._container_realpath(container_dir + "/ROOT",
                                          dst_path, True)
        if not target:
            Msg().err("Error: destination path escapes container:", dst_path)
            return self.STATUS_ERROR
        if dst_path.endswith("/") or os.path.isdir(target):
            target = os.path.join(target, os.path.basename(src.rstrip("/")))
        if not self._copy_path(src, target):
            Msg().err("Error: copying into container:", dst)
            return self.STATUS_ERROR
        return self.STATUS_OK

    def do_protect(self, cmdp):
        """
        protect: protect a container or image against deletion
        protect <container-id or repo/image:tag>
        """
        arg = cmdp.get("P1")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR

        if self.localrepo.get_container_id(arg):
            if not self.localrepo.protect_container(arg):
                Msg().err("Error: protect container failed")
                return self.STATUS_ERROR
            return self.STATUS_OK

        (imagerepo, tag) = self._check_imagespec(arg)
        if imagerepo:
            if self.localrepo.protect_imagerepo(imagerepo, tag):
                return self.STATUS_OK

        Msg().err("Error: protect image failed")
        return self.STATUS_ERROR

    def do_unprotect(self, cmdp):
        """
        unprotect: remove delete protection
        unprotect <container-id or repo/image:tag>
        """
        arg = cmdp.get("P1")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR

        if self.localrepo.get_container_id(arg):
            if not self.localrepo.unprotect_container(arg):
                Msg().err("Error: unprotect container failed")
                return self.STATUS_ERROR
            return self.STATUS_OK

        (imagerepo, tag) = self._check_imagespec(arg)
        if imagerepo:
            if self.localrepo.unprotect_imagerepo(imagerepo, tag):
                return self.STATUS_OK

        Msg().err("Error: unprotect image failed")
        return self.STATUS_ERROR

    def do_name(self, cmdp):
        """
        name: give a name alias to a container
        name <container-id> <container-name>
        """
        container_id = cmdp.get("P1")
        name = cmdp.get("P2")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        if not (self.localrepo.get_container_id(container_id) and name):
            Msg().err("Error: invalid container id or name")
            return self.STATUS_ERROR
        if not self.localrepo.set_container_name(container_id, name):
            Msg().err("Error: invalid container name")
            return self.STATUS_ERROR

        return self.STATUS_OK

    def do_rename(self, cmdp):
        """
        rename: change a name alias
        name <container-name> <new-container-name>
        """
        name = cmdp.get("P1")
        new_name = cmdp.get("P2")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        container_id = self.localrepo.get_container_id(name)
        if not container_id:
            Msg().err("Error: container does not exist")
            return self.STATUS_ERROR
        if self.localrepo.get_container_id(new_name):
            Msg().err("Error: new name already exists")
            return self.STATUS_ERROR
        if not self.localrepo.del_container_name(name):
            Msg().err("Error: name does not exist")
            return self.STATUS_ERROR
        if not self.localrepo.set_container_name(container_id, new_name):
            Msg().err("Error: setting new name")
            self.localrepo.set_container_name(container_id, name)
            return self.STATUS_ERROR

        return self.STATUS_OK

    def do_rmname(self, cmdp):
        """
        rmname: remove a name alias from container
        rmname <container-name>
        """
        name = cmdp.get("P1")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        if not name:
            Msg().err("Error: invalid container id or name")
            return self.STATUS_ERROR
        if not self.localrepo.del_container_name(name):
            Msg().err("Error: removing container name")
            return self.STATUS_ERROR

        Msg().out("Info: container name: %s removed." % name)
        return self.STATUS_OK

    def do_manifest(self, cmdp):
        """
        manifest: create, inspect, annotate, push and remove manifest lists
        manifest create [--amend] [--insecure] <list> <image> [<image> ...]
        manifest inspect [--insecure] [--verbose] <list-or-image>
        manifest annotate [--arch=] [--os=] [--os-version=] [--variant=] \
[--os-features=] <list> <image>
        manifest push [--purge] [--insecure] <list>
        manifest rm <list>

        Manifest lists are local state under <repo>/manifests/<repo>/<tag>/;
        the digests of the listed images are fetched from the registry, so
        the images must be pushed there before the list is created.
        --insecure talks plain http or skips TLS verification.
        Examples:
          manifest create myrepo/tool:multi myrepo/tool:amd64 myrepo/tool:arm64
          manifest annotate myrepo/tool:multi myrepo/tool:armv7 --arch=arm \
--variant=v7
          manifest push --purge myrepo/tool:multi
        """
        cmdp.move_options_front({
            "--registry": True, "--index": True, "--httpproxy": True,
            "--platform": True, "--arch": True, "--os": True,
            "--os-version": True, "--variant": True, "--os-features": True,
            "--amend": False, "--insecure": False, "--purge": False,
            "--verbose": False, "-p": False, "-v": False,
        })
        index_url = cmdp.get("--index=")
        registry_url = cmdp.get("--registry=")
        http_proxy = cmdp.get("--httpproxy=")
        platform = cmdp.get("--platform=")
        platform = "" if platform is False else platform
        cmdp.declare_options("--amend --insecure --purge -p -v --verbose "
                             "--arch= --os= --os-version= --variant= "
                             "--os-features=")
        amend = bool(cmdp.get("--amend"))
        insecure = bool(cmdp.get("--insecure")) or \
            bool(Config.conf['http_insecure'])
        purge = bool(cmdp.get("-p")) or bool(cmdp.get("--purge"))
        cmdp.get("-v")
        cmdp.get("--verbose")
        annotations = {
            "architecture": cmdp.get("--arch=") or "",
            "os": cmdp.get("--os=") or "",
            "os.version": cmdp.get("--os-version=") or "",
            "variant": cmdp.get("--variant=") or "",
            "os.features": self._manifest_features(cmdp),
        }
        subcommand = cmdp.get("P1")
        rest = [item for item in (cmdp.get("P+") or []) if item]
        if cmdp.missing_options():
            return self.STATUS_ERROR
        if insecure:
            Config.conf['http_insecure'] = True
        if subcommand == "inspect":
            return self._manifest_inspect(rest, platform, registry_url,
                                          index_url, http_proxy)
        if subcommand == "create":
            return self._manifest_create(rest, amend, registry_url,
                                         index_url, http_proxy)
        if subcommand == "annotate":
            return self._manifest_annotate(rest, annotations, registry_url,
                                           index_url, http_proxy)
        if subcommand == "push":
            return self._manifest_push(rest, purge, registry_url,
                                       index_url, http_proxy)
        if subcommand == "rm":
            return self._manifest_rm(rest)
        if not subcommand:
            Msg().err("Error: manifest requires a subcommand:"
                      " create, inspect, annotate, push or rm")
        else:
            Msg().err("Error: invalid manifest subcommand:", subcommand)
        return self.STATUS_ERROR

    @staticmethod
    def _manifest_features(cmdp):
        """Collect --os-features values written once or repeated"""
        features = []
        for value in cmdp.get("--os-features=", "CMD_OPT", True) or []:
            for item in str(value).split(","):
                item = item.strip()
                if item and item not in features:
                    features.append(item)
        return features

    def _manifest_registry(self, imagerepo, registry_url, index_url,
                           http_proxy):
        """Point the registry client at the registry of an image reference"""
        self._set_repository(registry_url, index_url, imagerepo, http_proxy)
        token = self.keystore.get(self.dockerioapi.registry_url)
        self.dockerioapi.set_v2_login_token(token)

    def _manifest_descriptor(self, imagerepo, tag):
        """Manifest list entry for one image, as the registry sees it"""
        (digest, size, media_type, manifest) = \
            self.dockerioapi.get_manifest_info(imagerepo, tag)
        if not digest or not manifest:
            return None
        if manifest_lists.is_list(manifest):
            Msg().err("Error: image is a manifest list, not a single image:",
                      imagerepo + ":" + tag)
            return None
        try:
            config_digest = manifest["config"]["digest"]
        except (KeyError, TypeError, AttributeError):
            config_digest = ""
        config = {}
        if config_digest:
            config = self.dockerioapi.get_image_config(imagerepo,
                                                       config_digest)
        return manifest_lists.descriptor(
            digest, size, media_type,
            manifest_lists.platform_from_config(config))

    def _manifest_inspect(self, rest, platform, registry_url, index_url,
                          http_proxy):
        """manifest inspect: print a local list or the registry manifest"""
        if not rest:
            Msg().err("Error: must specify a manifest list or image")
            return self.STATUS_ERROR
        (imagerepo, tag) = self._check_imagespec(rest[0])
        if not imagerepo:
            return self.STATUS_ERROR
        manifest_json = manifest_lists.load(self.localrepo.topdir,
                                            imagerepo, tag)
        if manifest_json is None:
            self._manifest_registry(imagerepo, registry_url, index_url,
                                    http_proxy)
            (dummy, manifest_json) = self.dockerioapi.get_manifest(
                imagerepo, tag, platform)
            if not manifest_json or (isinstance(manifest_json, dict) and
                                     manifest_json.get("errors")):
                Msg().err("Error: manifest not found:", rest[0])
                return self.STATUS_ERROR
        try:
            Msg().out(json.dumps(manifest_json, sort_keys=True,
                                 indent=4, separators=(',', ': ')))
        except (IOError, OSError, AttributeError, ValueError, TypeError):
            Msg().out(manifest_json)
            return self.STATUS_ERROR
        return self.STATUS_OK

    def _manifest_create(self, rest, amend, registry_url, index_url,
                         http_proxy):
        """manifest create: build a local list out of pushed images"""
        if len(rest) < 2:
            Msg().err("Error: must specify a manifest list and at least"
                      " one image")
            return self.STATUS_ERROR
        (list_repo, list_tag) = self._check_imagespec(rest[0])
        if not list_repo:
            return self.STATUS_ERROR
        topdir = self.localrepo.topdir
        existing = manifest_lists.load(topdir, list_repo, list_tag)
        if existing is not None and not amend:
            Msg().err("Error: manifest list already exists, use --amend:",
                      rest[0])
            return self.STATUS_ERROR
        manifest_list = existing or manifest_lists.new_list()
        added = 0
        for spec in rest[1:]:
            (imagerepo, tag) = self._check_imagespec(spec)
            if not imagerepo:
                return self.STATUS_ERROR
            self._manifest_registry(imagerepo, registry_url, index_url,
                                    http_proxy)
            entry = self._manifest_descriptor(imagerepo, tag)
            if entry is None:
                return self.STATUS_ERROR
            if manifest_lists.add_descriptor(manifest_list, entry):
                added += 1
            else:
                Msg().out("Info: manifest already in the list:", spec,
                          l=Msg.INF)
        try:
            manifest_lists.save(topdir, list_repo, list_tag, manifest_list)
        except ValueError as error:
            Msg().err("Error:", str(error))
            return self.STATUS_ERROR
        Msg().out("Info: manifest list %s with %d manifest(s)"
                  % (rest[0], len(manifest_list["manifests"])), l=Msg.INF)
        return self.STATUS_OK

    def _manifest_annotate(self, rest, annotations, registry_url, index_url,
                           http_proxy):
        """manifest annotate: fix the platform of one listed manifest"""
        if len(rest) < 2:
            Msg().err("Error: must specify a manifest list and one manifest")
            return self.STATUS_ERROR
        if not any(annotations.values()):
            Msg().err("Error: at least one annotation is required")
            return self.STATUS_ERROR
        (list_repo, list_tag) = self._check_imagespec(rest[0])
        if not list_repo:
            return self.STATUS_ERROR
        topdir = self.localrepo.topdir
        manifest_list = manifest_lists.load(topdir, list_repo, list_tag)
        if manifest_list is None:
            Msg().err("Error: no such manifest list:", rest[0])
            return self.STATUS_ERROR
        (imagerepo, tag) = self._check_imagespec(rest[1])
        if not imagerepo:
            return self.STATUS_ERROR
        self._manifest_registry(imagerepo, registry_url, index_url,
                                http_proxy)
        (digest, dummy, dummy2, manifest) = \
            self.dockerioapi.get_manifest_info(imagerepo, tag)
        if not digest or not manifest:
            return self.STATUS_ERROR
        if not manifest_lists.annotate(manifest_list, digest, annotations):
            Msg().err("Error: manifest not in the list:", rest[1])
            return self.STATUS_ERROR
        try:
            manifest_lists.save(topdir, list_repo, list_tag, manifest_list)
        except ValueError as error:
            Msg().err("Error:", str(error))
            return self.STATUS_ERROR
        Msg().out("Info: manifest annotated:", rest[1], l=Msg.INF)
        return self.STATUS_OK

    def _manifest_push(self, rest, purge, registry_url, index_url,
                       http_proxy):
        """manifest push: upload a local list to the registry"""
        if not rest:
            Msg().err("Error: must specify a manifest list")
            return self.STATUS_ERROR
        (imagerepo, tag) = self._check_imagespec(rest[0])
        if not imagerepo:
            return self.STATUS_ERROR
        topdir = self.localrepo.topdir
        manifest_list = manifest_lists.load(topdir, imagerepo, tag)
        if manifest_list is None:
            Msg().err("Error: no such manifest list:", rest[0])
            return self.STATUS_ERROR
        self._manifest_registry(imagerepo, registry_url, index_url,
                                http_proxy)
        if not self.dockerioapi.push_manifest_list(imagerepo, tag,
                                                   manifest_list):
            Msg().err("Error: pushing manifest list:", rest[0])
            return self.STATUS_ERROR
        Msg().out("Info: manifest list pushed:", rest[0], l=Msg.INF)
        if purge:
            manifest_lists.remove(topdir, imagerepo, tag)
        return self.STATUS_OK

    def _manifest_rm(self, rest):
        """manifest rm: delete a local manifest list"""
        if not rest:
            Msg().err("Error: must specify a manifest list")
            return self.STATUS_ERROR
        (imagerepo, tag) = self._check_imagespec(rest[0])
        if not imagerepo:
            return self.STATUS_ERROR
        if not manifest_lists.remove(self.localrepo.topdir, imagerepo, tag):
            Msg().err("Error: no such manifest list:", rest[0])
            return self.STATUS_ERROR
        Msg().out("Info: manifest list removed:", rest[0], l=Msg.INF)
        return self.STATUS_OK

    def _build_cleanup(self, container_ids):
        """Delete build containers created for intermediate/failed stages"""
        for container_id in container_ids:
            self.localrepo.del_container(container_id)

    def _build_stage_base(self, base_imagespec, platform, stage_containers):
        """Resolve the FROM of a build stage to a fresh container id: pull
        the image if needed and create a container from it, or clone the
        container of a previously built stage referred to by name"""
        if base_imagespec in stage_containers:
            container_id = ContainerStructure(
                self.localrepo, stage_containers[base_imagespec]).clone()
            if not container_id:
                Msg().err("Error: duplicating build stage:", base_imagespec)
            return container_id

        (base_imagerepo, base_tag) = self._check_imagespec(base_imagespec)
        if not base_imagerepo:
            return None

        if not self.localrepo.cd_imagerepo(base_imagerepo, base_tag):
            Msg().out("Info: pulling base image:", base_imagespec, l=Msg.INF)
            self._set_repository(None, None, base_imagerepo, None)
            v2_auth_token = self.keystore.get(self.dockerioapi.registry_url)
            self.dockerioapi.set_v2_login_token(v2_auth_token)
            if not self.dockerioapi.get(base_imagerepo, base_tag, platform):
                Msg().err("Error: pulling base image failed:", base_imagespec)
                return None

        if self.localrepo.cd_imagerepo(base_imagerepo, base_tag):
            image_platform = self.localrepo.get_image_platform_fmt()
            wanted = platform or (HostInfo().osversion() + "/" +
                                  HostInfo().arch("docker"))
            if isinstance(image_platform, str) and \
                    image_platform != wanted and "unknown" not in image_platform:
                Msg().out("Warning: base image platform", image_platform,
                          "differs from", wanted, l=Msg.WAR)

        container_id = self._create(base_imagerepo + ":" + base_tag)
        if not container_id:
            Msg().err("Error: creating build container from base image")

        return container_id

    def do_build(self, cmdp):
        """
        build: build a container image from a Dockerfile
        build [options]  PATH
        -f=<Dockerfile>              :Alternate Dockerfile (default: PATH/Dockerfile)
        --file=<Dockerfile>          :Alternate Dockerfile (default: PATH/Dockerfile)
        -t=<repo/image:tag>          :Repository and tag to apply to the built image
        --tag=<repo/image:tag>       :Repository and tag to apply to the built image
        --build-arg=<VAR=VALUE>      :Set a build-time ARG variable (repeatable)
        --platform=os/arch           :Pull the base image for this platform
        --force                      :Replace the image tag if it already exists
        --name=<container-name>      :Name given to the resulting build container
        --cache-from=<image>         :Reuse layers from the build cache of an image (repeatable)
        --no-cache                   :Do not use cached build layers
        --iidfile=<file>             :Write the image ID to the file

        Multi-stage Dockerfiles are supported: FROM <image> AS <name>
        followed later by COPY --from=<name-or-index> <src> <dest>, and by
        FROM <name> to continue building on top of an earlier stage.
        RUN instructions execute using the container execution mode
        currently configured, see: udocker setup --execmode. ADD does not
        fetch remote URLs.

        Examples:
          udocker build -t myrepo/myimage:latest .
          udocker build -f Dockerfile.alt -t myrepo/myimage:latest .
        """
        dockerfile = cmdp.get("-f=") or cmdp.get("--file=")
        imagespec = cmdp.get("-t=") or cmdp.get("--tag=")
        build_args = cmdp.get("--build-arg=", "CMD_OPT", True)
        platform = cmdp.get("--platform=")
        force = cmdp.get("--force")
        name = cmdp.get("--name=")
        target = cmdp.get("--target=")
        iidfile = cmdp.get("--iidfile=")
        no_cache = cmdp.get("--no-cache")
        cache_from = cmdp.get("--cache-from=", "CMD_OPT", True) or []
        cmdp.get("--pull")
        cmdp.get("--progress=")
        cmdp.get("--label=", "CMD_OPT", True)
        cmdp.get("--rm")
        cmdp.get("--no-rm")
        context_dir = cmdp.get("P1") or "."
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR

        if not FileUtil(context_dir).isdir():
            Msg().err("Error: build context directory not found:", context_dir)
            return self.STATUS_ERROR

        if not dockerfile:
            dockerfile = context_dir.rstrip("/") + "/Dockerfile"
        if not os.path.isfile(dockerfile):
            Msg().err("Error: Dockerfile not found:", dockerfile)
            return self.STATUS_ERROR

        imagerepo = tag = None
        if imagespec:
            (imagerepo, tag) = self._check_imagespec(imagespec)
            if not imagerepo:
                return self.STATUS_ERROR
            if not force and self.localrepo.cd_imagerepo(imagerepo, tag):
                Msg().err("Error: image tag already exists:", imagespec,
                          "(use --force to replace)")
                return self.STATUS_ERROR

        try:
            instructions = DockerfileParser().parse(dockerfile)
        except (IOError, OSError) as error:
            Msg().err("Error: reading Dockerfile:", error)
            return self.STATUS_ERROR

        try:
            stages = DockerfileParser.split_stages(instructions)
        except ValueError as error:
            Msg().err("Error:", error)
            return self.STATUS_ERROR

        if not stages:
            Msg().err("Error: Dockerfile must start with a FROM instruction")
            return self.STATUS_ERROR

        if target:
            wanted = str(target).strip()
            cut = None
            for (index, stage) in enumerate(stages):
                if (stage.get("name") or str(index)) == wanted:
                    cut = index
                    break
            if cut is None:
                Msg().err("Error: --target stage not found:", wanted)
                return self.STATUS_ERROR
            stages = stages[:cut + 1]

        cache_entries = {}
        for cache_ref in cache_from:
            (cache_repo, cache_tag) = self._check_imagespec(cache_ref)
            if not cache_repo:
                return self.STATUS_ERROR
            if not self.localrepo.cd_imagerepo(cache_repo, cache_tag):
                Msg().err("Error: cache-from image not found:", cache_ref)
                return self.STATUS_ERROR
            (cache_json, dummy) = self.localrepo.get_image_attributes()
            if not cache_json:
                Msg().err("Error: cache-from image not found:", cache_ref)
                return self.STATUS_ERROR
            stored_cache = cache_json.get("build_cache") or {}
            if isinstance(stored_cache, dict):
                cache_entries.update(stored_cache)

        stage_containers = {}     # stage name/index (str) -> container id
        stage_roots = {}          # stage name/index (str) -> container ROOT
        all_container_ids = []
        builder = None
        container_id = None

        for (index, stage) in enumerate(stages):
            base_imagespec = stage["image"]
            if base_imagespec.lower() == "scratch":
                Msg().err("Error: FROM scratch is not supported")
                self._build_cleanup(all_container_ids)
                return self.STATUS_ERROR

            container_id = self._build_stage_base(
                base_imagespec, platform, stage_containers)
            if not container_id:
                self._build_cleanup(all_container_ids)
                return self.STATUS_ERROR

            all_container_ids.append(container_id)
            Msg().out("Info: build stage %d/%d, container: %s" %
                      (index + 1, len(stages), container_id), l=Msg.INF)
            # only the final stage is committed, intermediate ones need no
            # diff layers (their ROOT is only used by COPY --from)
            builder = ContainerBuilder(self.localrepo, container_id,
                                       context_dir,
                                       collect_layers=(index ==
                                                       len(stages) - 1),
                                       no_cache=no_cache,
                                       cache_from=(cache_entries
                                                   if index == len(stages) - 1
                                                   else None))
            builder.set_build_args(build_args)
            builder.set_stage_roots(stage_roots)
            if not builder.run_instructions(stage["instructions"]):
                self._build_cleanup(all_container_ids)
                return self.STATUS_ERROR

            stage_roots[str(index)] = builder.container_root
            stage_containers[str(index)] = container_id
            if stage["name"]:
                stage_roots[stage["name"]] = builder.container_root
                stage_containers[stage["name"]] = container_id

        self._build_cleanup(all_container_ids[:-1])

        if name and not self.localrepo.set_container_name(container_id, name):
            Msg().out("Warning: invalid container name, container kept as:",
                      container_id, l=Msg.WAR)

        if imagerepo:
            if force and self.localrepo.cd_imagerepo(imagerepo, tag):
                self.localrepo.del_imagerepo(imagerepo, tag, force=True)
            if not builder.commit(imagerepo, tag):
                Msg().err("Error: committing built image")
                self.localrepo.del_container(container_id)
                return self.STATUS_ERROR
            Msg().out("Info: image built:", imagerepo + ":" + tag, l=Msg.INF)
            if iidfile:
                image_id = builder.container_json.get("id") or ""
                try:
                    with open(str(iidfile), "w") as handle:
                        handle.write("sha256:" + image_id)
                except (IOError, OSError) as error:
                    Msg().err("Error: writing --iidfile:", str(error))
            if not name:
                self.localrepo.del_container(container_id)
        else:
            Msg().out(container_id)

        return self.STATUS_OK

    @staticmethod
    def _recorded_command(container_dir):
        """The command recorded by the last run, empty dict when missing"""
        if not isinstance(container_dir, (str, bytes)):
            return {}
        try:
            with open(container_dir + "/cmd.json", "r") as filep:
                recorded = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            return {}
        return recorded if isinstance(recorded, dict) else {}

    @classmethod
    def _container_argv(cls, container_dir, config):
        """Command tokens of the container: last run first, image next"""
        recorded = cls._recorded_command(container_dir)
        if recorded:
            parts = _as_command_list(recorded.get("entrypoint"))
            parts.extend(_as_command_list(recorded.get("cmd")))
            if parts:
                return parts
        if isinstance(config, dict):
            parts = _as_command_list(config.get("Entrypoint"))
            parts.extend(_as_command_list(config.get("Cmd")))
            return parts
        return []

    @staticmethod
    def _container_mounts(localrepo, container_dir):
        """Docker Mounts entries from the recorded volume bindings"""
        mounts = []
        if not isinstance(container_dir, (str, bytes)):
            return mounts
        try:
            with open(container_dir + "/volumes.json", "r") as filep:
                specs = json.load(filep)
        except (IOError, OSError, ValueError, TypeError):
            return mounts
        if not isinstance(specs, list):
            return mounts
        for spec in specs:
            (source, destination) = str(spec).split(":", 1)
            if source.startswith("/"):
                mounts.append({
                    "Type": "bind", "Name": "", "Source": source,
                    "Destination": destination, "Driver": "",
                    "Mode": "", "RW": True, "Propagation": "",
                })
            else:
                mounts.append({
                    "Type": "volume", "Name": source,
                    "Source": localrepo.get_volume_path(source),
                    "Destination": destination, "Driver": "local",
                    "Mode": "", "RW": True, "Propagation": "",
                })
        return mounts

    @staticmethod
    def _docker_state_name(status):
        """Docker State.Status value from the udocker status text"""
        if status == "Running":
            return "running"
        if status.startswith("Exited") or status == "Interrupted":
            return "exited"
        if status == "Paused":
            return "paused"
        return "created"

    def _inspect_container(self, container_id):
        """Docker shaped metadata of a container"""
        container_dir = self.localrepo.cd_container(container_id) or ""
        try:
            (dummy, container_json) = ContainerStructure(
                self.localrepo, container_id).get_container_attr()
        except (AttributeError, KeyError, ValueError, TypeError):
            container_json = {}
        if not isinstance(container_json, dict):
            container_json = {}
        config = container_json.get("config")
        config = dict(config) if isinstance(config, dict) else {}
        state = _read_state(container_dir)
        status = self._container_status(container_dir)
        timestamps = state.get("timestamp", "") or ""
        running = status in ("Running", "Paused")
        try:
            exit_code = int(state.get("exitcode") or 0)
        except (TypeError, ValueError):
            exit_code = 0
        try:
            pid = int(state.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        recorded = self._recorded_command(container_dir)
        if recorded:
            entrypoint = _as_command_list(recorded.get("entrypoint"))
            if entrypoint:
                config["Entrypoint"] = entrypoint
            config["Cmd"] = _as_command_list(recorded.get("cmd"))
        argv = self._container_argv(container_dir, config)
        image = ""
        if isinstance(container_dir, (str, bytes)):
            try:
                with open(container_dir + "/imagerepo.name", "r") as filep:
                    image = filep.read().strip()
            except (IOError, OSError):
                image = ""
        names = self.localrepo.get_container_name(container_id) or []
        name = "/" + str(names[0]) if names else "/" + container_id
        config.setdefault("Hostname", "")
        config.setdefault("Domainname", "")
        config.setdefault("User", "")
        config.setdefault("AttachStdin", False)
        config.setdefault("AttachStdout", False)
        config.setdefault("AttachStderr", False)
        config.setdefault("Tty", False)
        config.setdefault("Env", [])
        config.setdefault("Cmd", argv[1:] if argv else [])
        config.setdefault("Entrypoint", None)
        config.setdefault("Image", image)
        config.setdefault("Volumes", None)
        config.setdefault("WorkingDir", "")
        config.setdefault("Labels", {})
        image_labels = config.get("Labels")
        if not isinstance(image_labels, dict):
            image_labels = {}
        merged_labels = dict(image_labels)
        merged_labels.update(_container_labels(container_dir))
        config["Labels"] = merged_labels
        port_bindings = {}
        for mapping in state.get("ports") or []:
            parsed = parse_port_spec(mapping)
            if not parsed:
                continue
            (address, host, container, proto) = parsed
            port_bindings.setdefault("%s/%s" % (container, proto),
                                     []).append({"HostIp": address or
                                                 "0.0.0.0",
                                                 "HostPort": host})
        mounts = self._container_mounts(self.localrepo, container_dir)
        binds = []
        if isinstance(container_dir, (str, bytes)):
            try:
                with open(container_dir + "/volumes.json", "r") as filep:
                    binds = [str(item) for item in json.load(filep)]
            except (IOError, OSError, ValueError, TypeError):
                binds = []
        created = ""
        if isinstance(container_dir, (str, bytes)):
            try:
                created = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ",
                    time.gmtime(os.path.getmtime(
                        container_dir + "/container.json")))
            except (IOError, OSError, TypeError):
                created = ""
        docker_state = {
            "Status": self._docker_state_name(status),
            "Running": running,
            "Paused": status == "Paused",
            "Restarting": False,
            "OOMKilled": False,
            "Dead": False,
            "Pid": pid,
            "ExitCode": exit_code,
            "Error": "",
            "StartedAt": timestamps if running else "",
            "FinishedAt": "" if running else timestamps,
        }
        health = supervisor.health_status(container_dir)
        if health.get("Status"):
            docker_state["Health"] = health
        return {
            "Id": container_hex_id(container_id),
            "Created": created,
            "Path": argv[0] if argv else "",
            "Args": argv[1:] if argv else [],
            "State": docker_state,
            "Image": image,
            "Name": name,
            "RestartCount": 0,
            "Driver": "udocker",
            "Platform": "linux",
            "Mounts": mounts,
            "Config": config,
            "HostConfig": {
                "Binds": binds,
                "NetworkMode": "host",
                "DeviceRequests": self._recorded_gpus(container_dir),
                "PortBindings": port_bindings,
                "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
                "AutoRemove": False,
                "Privileged": False,
            },
            "NetworkSettings": {
                "Ports": port_bindings,
                "Networks": {"host": {
                    "NetworkID": "", "Driver": "host", "Gateway": "",
                    "IPAddress": "", "IPPrefixLen": 0,
                }},
            },
        }

    def _inspect_image(self, imagerepo, tag):
        """Docker shaped metadata of an image tag"""
        (container_json, dummy) = self.localrepo.get_image_attributes()
        if not isinstance(container_json, dict):
            container_json = {}
        config = container_json.get("config")
        config = dict(config) if isinstance(config, dict) else {}
        layers = self.localrepo.get_layers(imagerepo, tag) or []
        layer_ids = []
        size = 0
        for (layer_path, layer_size) in layers:
            size += layer_size
            layer_name = os.path.basename(str(layer_path))
            if layer_name.endswith(".layer"):
                layer_name = layer_name[:-len(".layer")]
            layer_ids.append(layer_name)
        created = container_json.get("created") or ""
        digest = self.localrepo.get_image_digest(imagerepo, tag)
        repo_digests = []
        if isinstance(digest, str) and digest:
            repo_digests = ["%s@%s" % (imagerepo, digest)]
        return {
            "Id": self._image_id(),
            "RepoTags": ["%s:%s" % (imagerepo, tag)],
            "RepoDigests": repo_digests,
            "Parent": "",
            "Comment": container_json.get("comment") or "",
            "Created": created,
            "DockerVersion": container_json.get("docker_version") or "",
            "Author": container_json.get("author") or "",
            "Config": config,
            "Architecture": container_json.get("architecture") or "unknown",
            "Os": container_json.get("os") or "linux",
            "Size": size,
            "VirtualSize": size,
            "GraphDriver": {"Name": "udocker", "Data": {}},
            "RootFS": {"Type": "layers", "Layers": layer_ids},
            "Metadata": {"LastTagTime": created},
        }

    def _inspect_one(self, name, obj_type=""):
        """Docker shaped object for one name, None when not found"""
        if not name:
            return None
        container_id = ""
        if obj_type != "image":
            container_id = self.localrepo.get_container_id(name)
        if container_id:
            return self._inspect_container(container_id)
        if obj_type == "container":
            return None
        (imagerepo, tag) = self._check_imagespec(name)
        if imagerepo and self.localrepo.cd_imagerepo(imagerepo, tag):
            return self._inspect_image(imagerepo, tag)
        return None

    def do_inspect(self, cmdp):
        """
        inspect: print docker-like metadata JSON of containers or images
        inspect [options] <name|id> [<name|id> ...]
        -f, --format=<template>   :render each object with a Go-template
        --type=<container|image>  :restrict the object type
        -s, --size                :accepted, size is always included
        -p                        :print container ROOT paths (udocker)
        """
        template = cmdp.get("--format=") or cmdp.get("-f=")
        obj_type = cmdp.get("--type=")
        print_dir = cmdp.get("-p")
        dummy = cmdp.get("-s") or cmdp.get("--size")
        cmdp.get("--platform=")
        objects = cmdp.get("P*") or []
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        if not objects:
            docker_usage_error("inspect")
            return self.STATUS_ERROR
        data = []
        missing = []
        for name in objects:
            item = self._inspect_one(name, obj_type or "")
            if item is None:
                missing.append(name)
            else:
                data.append(item)
        if print_dir:
            for name in objects:
                container_id = self.localrepo.get_container_id(name)
                container_dir = ""
                if container_id:
                    container_dir = self.localrepo.cd_container(container_id)
                if not container_dir:
                    Msg().err("Error: -p requires a container:", name)
                    return self.STATUS_ERROR
                Msg().out(str(container_dir) + "/ROOT")
            return self.STATUS_OK
        if template:
            for item in data:
                Msg().out(render_template(template, item))
            if not data:
                Msg().out("")
        else:
            Msg().out(json.dumps(data, sort_keys=True, indent=4,
                                 separators=(',', ': ')))
        if not missing:
            return self.STATUS_OK
        for name in missing:
            Msg().err("Error: No such object: " + str(name))
        return self.STATUS_ERROR

    def do_verify(self, cmdp):
        """
        verify: verify an image
        verify <repo/image:tag>
        """
        (imagerepo, tag) = self._check_imagespec(cmdp.get("P1"))
        if (not imagerepo) or cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR

        Msg().out("Info: verifying: %s:%s" % (imagerepo, tag), l=Msg.INF)
        if not self.localrepo.cd_imagerepo(imagerepo, tag):
            Msg().err("Error: selecting image and tag")
            return self.STATUS_ERROR

        if self.localrepo.verify_image():
            Msg().out("Info: image Ok", l=Msg.INF)
            return self.STATUS_OK

        Msg().err("Error: image verification failure")
        return self.STATUS_ERROR

    def do_setup(self, cmdp):
        """
        setup: change container execution settings
        setup [options] <container-id>
        --execmode=<mode>       :select execution mode from below
        --force                 :force setup change
        --purge                 :clean mountpoints and files created by udocker
        --fixperm               :fix permissions of the container files
        --nvidia                :add NVIDIA libraries and binaries

        <mode> is one of the following execution modes:
        P1: proot accelerated mode using seccomp filtering (default)
        P2: proot accelerated mode disabled
        F1: fakechroot starting executables via direct loader invocation
        F2: like F1 plus protected environment and modified ld.so
        F3: fakechroot plus patching of elf headers in binaries and libs
        F4: like F3 plus support for newly created executables via
            dynamic patching of elf headers in binaries and libs
        R1: runc using rootless namespaces, requires recent kernel
            with user namespace support enabled
        R2: proot with root emulation running on top of runc to avoid
            most of the errors related to change of uid or gid
        R3: same as R2 but with proot accelerated mode disabled
        S1: singularity, requires a local installation of singularity,
            if singularity is available in the PATH udocker will use
            it to execute the container
        """
        container_id = cmdp.get("P1")
        xmode = cmdp.get("--execmode=")
        force = cmdp.get("--force")
        nvidia = cmdp.get("--nvidia")
        purge = cmdp.get("--purge")
        fixperm = cmdp.get("--fixperm")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR

        container_dir = self.localrepo.cd_container(container_id)
        if not container_dir:
            Msg().err("Error: invalid container id")
            return self.STATUS_ERROR

        if xmode and self.localrepo.isprotected_container(container_id):
            Msg().err("Error: container is protected")
            return self.STATUS_ERROR

        if purge:
            FileBind(self.localrepo, container_id).restore(force)
            MountPoint(self.localrepo, container_id).restore()

        if fixperm:
            FileUtil(container_dir + "/ROOT").rchmod()

        nvidia_mode = NvidiaMode(self.localrepo, container_id)
        if nvidia:
            nvidia_mode.set_mode(force)

        exec_mode = ExecutionMode(self.localrepo, container_id)
        if xmode:
            if exec_mode.set_mode(xmode.upper(), force):
                return self.STATUS_OK
            return self.STATUS_ERROR

        if xmode or not (xmode or force or nvidia or purge or fixperm):
            Msg().out("execmode: %s" % (exec_mode.get_mode()))
            Msg().out("nvidiamode: %s" % (nvidia_mode.get_mode()))

        return self.STATUS_OK

    def do_install(self, cmdp):
        """
        install: download and install the udocker tools and libraries
        install [options]
        --force                    :force reinstall
        --purge                    :remove files (be careful)
        """
        if cmdp is not None:
            force = cmdp.get("--force")
            purge = cmdp.get("--purge")
            if cmdp.missing_options():  # syntax error
                return self.STATUS_ERROR
        else:
            force = False
            purge = False

        utools = UdockerTools(self.localrepo)
        if purge:
            utools.purge()

        if utools.install(force):
            return self.STATUS_OK

        return self.STATUS_ERROR

    def do_showconf(self, cmdp):
        """
        showconf: Print all configuration options
        """
        cmdp.get("showconf", "CMD")
        if cmdp.missing_options():  # syntax error
            return self.STATUS_ERROR

        Msg().out(80*"-")
        Msg().out("\t\tConfiguration options")
        for (key, value) in Config.conf.items():
            Msg().out(key, '=', value)

        Msg().out(80*"-")
        return self.STATUS_OK

    def do_version(self, cmdp):
        """
        version: print docker client and server version information
        -f, --format=<template>   :render the information with a Go-template
        """
        template = cmdp.get("--format=") or cmdp.get("-f=")
        short = bool(cmdp.get("-V", "GEN_OPT") or cmdp.get("-v", "GEN_OPT") or
                     cmdp.get("--version", "GEN_OPT"))
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        (client, server) = _version_model()
        if short:
            Msg().out("udocker version %s, build %s"
                      % (client["Version"], client["GitCommit"]))
            return self.STATUS_OK
        if template == "json":
            Msg().out(json.dumps({"Client": client, "Server": server},
                                 separators=(",", ":")))
            return self.STATUS_OK
        if template:
            Msg().out(render_template(template,
                                      {"Client": client, "Server": server}))
            return self.STATUS_OK
        for line in _version_lines(client, server):
            Msg().out(line)
        return self.STATUS_OK

    def _info_models(self):
        """The docker info values: client fields and the rootless engine"""
        (commit, built) = _build_info()
        hostinfo = HostInfo()
        containers = self.localrepo.get_containers_list(False)
        running = 0
        paused = 0
        for item in containers:
            container_dir = self.localrepo.cd_container(item[0]) or ""
            status = self._container_status(container_dir)
            if status == "Paused":
                paused += 1
            elif status == "Running":
                running += 1
        topdir = str(Config.conf['topdir'])
        arch = hostinfo.arch() or "unknown"
        digest = hashlib.sha256(("udocker:" + topdir).encode()).hexdigest()
        engine_id = "%s-%s-%s-%s-%s" % (digest[:8], digest[8:12],
                                        digest[12:16], digest[16:20],
                                        digest[20:32])
        client = {
            "Version": __version__,
            "GitCommit": commit,
            "GoVersion": "python %s" % sys.version.split()[0],
            "Os": "linux",
            "Arch": arch,
            "BuildTime": built,
            "Context": "default",
            "Debug": _debug_enabled(),
            "Plugins": None,
            "Warnings": None,
        }
        server = {
            "ID": engine_id,
            "Containers": len(containers),
            "ContainersRunning": running,
            "ContainersPaused": paused,
            "ContainersStopped": len(containers) - running - paused,
            "Images": len(self.localrepo.get_imagerepos()),
            "Driver": "udocker",
            "DriverStatus": [["Repository", topdir]],
            "Plugins": {"Volume": ["local"], "Network": ["host"],
                        "Log": ["udocker"]},
            "LoggingDriver": "udocker",
            "CgroupDriver": "none",
            "KernelVersion": hostinfo.oskernel() or "",
            "OperatingSystem": _os_pretty_name(),
            "OSType": "linux",
            "Architecture": arch,
            "NCPU": os.cpu_count() or 0,
            "MemTotal": extras.mem_total_bytes(),
            "DockerRootDir": topdir,
            "HttpProxy": os.environ.get("HTTP_PROXY", ""),
            "HttpsProxy": os.environ.get("HTTPS_PROXY", ""),
            "NoProxy": os.environ.get("NO_PROXY", ""),
            "Name": socket.gethostname(),
            "ExperimentalBuild": False,
            "ServerVersion": __version__,
            "Swarm": {"LocalNodeState": "inactive",
                      "ControlAvailable": False, "Error": "",
                      "RemoteManagers": None, "Nodes": 0, "Managers": 0,
                      "Cluster": None},
            "LiveRestoreEnabled": False,
            "SecurityOptions": [],
        }
        return (client, server)

    def _print_info(self, client, server):
        """The docker info text layout, one line per printed field"""
        Msg().out("Client:")
        Msg().out(" Version:   ", client["Version"])
        Msg().out(" Context:   ", client["Context"])
        Msg().out(" Debug Mode:", "true" if client["Debug"] else "false")
        Msg().out("")
        Msg().out("Server:")
        Msg().out(" Containers:", server["Containers"])
        Msg().out("  Running:", server["ContainersRunning"])
        Msg().out("  Paused:", server["ContainersPaused"])
        Msg().out("  Stopped:", server["ContainersStopped"])
        Msg().out(" Images:", server["Images"])
        for (label, key) in ((" Server Version:", "ServerVersion"),
                             (" Storage Driver:", "Driver")):
            value = server.get(key)
            if value:
                Msg().out(label, value)
        for pair in server.get("DriverStatus") or []:
            Msg().out("  %s: %s" % (pair[0], pair[1]))
        for (label, key) in ((" Logging Driver:", "LoggingDriver"),
                             (" Cgroup Driver:", "CgroupDriver")):
            value = server.get(key)
            if value:
                Msg().out(label, value)
        Msg().out(" Plugins:")
        for (label, key) in (("  Volume:", "Volume"),
                             ("  Network:", "Network"),
                             ("  Log:", "Log")):
            Msg().out(label, " ".join(server["Plugins"][key]))
        Msg().out(" Swarm:", server["Swarm"]["LocalNodeState"])
        for (label, key) in ((" Kernel Version:", "KernelVersion"),
                             (" Operating System:", "OperatingSystem"),
                             (" OSType:", "OSType"),
                             (" Architecture:", "Architecture")):
            value = server.get(key)
            if value:
                Msg().out(label, value)
        Msg().out(" CPUs:", server["NCPU"])
        Msg().out(" Total Memory:", extras.bytes_size(server["MemTotal"]))
        for (label, key) in ((" Name:", "Name"),
                             (" ID:", "ID"),
                             (" Docker Root Dir:", "DockerRootDir")):
            value = server.get(key)
            if value:
                Msg().out(label, value)
        Msg().out(" Debug Mode:", "true" if client["Debug"] else "false")
        for (label, key) in ((" HTTP Proxy:", "HttpProxy"),
                             (" HTTPS Proxy:", "HttpsProxy"),
                             (" No Proxy:", "NoProxy")):
            value = server.get(key)
            if value:
                Msg().out(label, value)
        Msg().out(" Experimental:", "true"
                  if server["ExperimentalBuild"] else "false")
        Msg().out(" Insecure Registries:")
        Msg().out("  127.0.0.0/8")
        Msg().out(" Live Restore Enabled:", "true"
                  if server["LiveRestoreEnabled"] else "false")

    def do_info(self, cmdp):
        """
        info: print docker client, engine and host information
        -f, --format=<template>   :render the information with a Go-template
        """
        template = cmdp.get("--format=") or cmdp.get("-f=")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        (client, server) = self._info_models()
        data = dict(server)
        data["ClientInfo"] = client
        if template == "json":
            Msg().out(json.dumps(data, separators=(",", ":")))
            return self.STATUS_OK
        if template:
            Msg().out(render_template(template, data))
            return self.STATUS_OK
        self._print_info(client, server)
        return self.STATUS_OK

    def _events_snapshot(self):
        """Status of every container, used to derive events"""
        snapshot = {}
        for (container_id, image, names) in \
                self.localrepo.get_containers_list(False):
            container_dir = self.localrepo.cd_container(container_id) or ""
            state = _read_state(container_dir)
            if isinstance(names, (list, tuple)):
                name = str(names[0]) if names else ""
            else:
                name = str(names or "")
            snapshot[container_id] = {
                "id": container_id,
                "status": state.get("status", ""),
                "timestamp": state.get("timestamp", ""),
                "name": name,
                "image": image or "",
            }
        return snapshot

    @staticmethod
    def _event_record(action, container, epoch):
        """Docker events JSON record"""
        attributes = {"image": container.get("image", ""),
                      "name": container.get("name", "")}
        return {
            "status": action,
            "id": container.get("id", ""),
            "from": container.get("image", ""),
            "Type": "container",
            "Action": action,
            "Actor": {"ID": container.get("id", ""),
                      "Attributes": attributes},
            "scope": "local",
            "time": int(epoch),
            "timeNano": int(epoch * 1000000000),
        }

    @staticmethod
    def _event_diff(old, new):
        """Events implied by moving from one snapshot to the next"""
        events = []
        for (container_id, item) in new.items():
            previous = old.get(container_id)
            if previous is None:
                events.append(("create", container_id, item))
                if item["status"] == "running":
                    events.append(("start", container_id, item))
                continue
            if previous["status"] == item["status"]:
                continue
            status = item["status"]
            if status == "running":
                action = ("unpause" if previous["status"] == "paused"
                          else "start")
            elif status == "paused":
                action = "pause"
            elif status in ("exited", "interrupted"):
                action = "die"
            else:
                action = ""
            if action:
                events.append((action, container_id, item))
        for (container_id, item) in old.items():
            if container_id not in new:
                events.append(("destroy", container_id, item))
        return events

    def _event_matches(self, action, container, filters):
        """Apply docker events --filter items to one event"""
        for entry in filters:
            (key, separator, value) = str(entry).partition("=")
            if not separator:
                return False
            values = [item for item in value.split(",") if item]
            if key in ("event", "action"):
                if action not in values:
                    return False
            elif key == "container":
                if not any(item in container.get("id", "") or
                           item == container.get("name") for item in values):
                    return False
            elif key == "image":
                if not any(item in container.get("image", "")
                           for item in values):
                    return False
            elif key == "type":
                if "container" not in values:
                    return False
            else:
                return False
        return True

    def _emit_event(self, action, epoch, container, template, filters):
        """Print one event when it passes the filters"""
        if not self._event_matches(action, container, filters):
            return
        record = self._event_record(action, container, epoch)
        if template and template != "json":
            Msg().out(render_template(template, record))
        else:
            Msg().out(json.dumps(record, sort_keys=True))
        sys.stdout.flush()

    def do_events(self, cmdp):
        """
        events: stream container events from the repository state
        events [options]
        --since=<time>             :start with events after a time/duration
        --until=<time>             :stop at a time/duration
        -f, --filter=<key=value>   :filter by event/container/image/type
        --format=<template>        :render each event with a Go-template
        """
        since_arg = cmdp.get("--since=")
        until_arg = cmdp.get("--until=")
        filters = list(cmdp.get("-f=", "CMD_OPT", True))
        filters.extend(cmdp.get("--filter=", "CMD_OPT", True))
        template = cmdp.get("--format=")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        since = _parse_time_arg(since_arg)
        until = _parse_time_arg(until_arg)
        snapshot = self._events_snapshot()
        if since is not None:
            initial = []
            for (container_id, item) in snapshot.items():
                epoch = _parse_timestamp(item.get("timestamp", ""))
                if epoch is None or epoch < since:
                    continue
                status = item.get("status", "")
                action = {"running": "start", "paused": "pause",
                          "exited": "die", "interrupted": "die"}.get(status)
                if action:
                    initial.append((epoch, action, item))
            for (epoch, action, item) in sorted(initial,
                                                key=lambda entry: entry[0]):
                self._emit_event(action, epoch, item, template, filters)
        try:
            while True:
                if until is not None and time.time() >= until:
                    return self.STATUS_OK
                time.sleep(0.5)
                current = self._events_snapshot()
                for (action, dummy, item) in self._event_diff(snapshot,
                                                              current):
                    self._emit_event(action, time.time(), item, template,
                                     filters)
                snapshot = current
        except KeyboardInterrupt:
            return self.STATUS_OK

    def do_completion(self, cmdp):
        """
        completion: print a shell completion script
        completion bash|zsh|fish
        """
        shell = cmdp.get("P1")
        if cmdp.missing_options():
            return self.STATUS_ERROR
        if shell == "bash":
            Msg().out(
                "_udocker() {\n"
                "    local cur=\"${COMP_WORDS[COMP_CWORD]}\"\n"
                "    local -a typed lines\n"
                "    local out line last=\"\"\n"
                "    typed=(\"${COMP_WORDS[@]:1:$((COMP_CWORD - 1))}\")\n"
                "    out=\"$(\"${COMP_WORDS[0]}\" __complete \"--word=$cur\""
                " \"${typed[@]}\" 2>/dev/null)\"\n"
                "    while IFS= read -r line; do\n"
                "        case \"$line\" in\n"
                "            :[0-9]*) last=\"$line\" ;;\n"
                "            \"\") ;;\n"
                "            *) lines+=(\"$line\") ;;\n"
                "        esac\n"
                "    done <<< \"$out\"\n"
                "    COMPREPLY=(\"${lines[@]}\")\n"
                "    if [ \"$last\" = \":0\" ]; then\n"
                "        compopt -o default 2>/dev/null\n"
                "    fi\n"
                "}\n"
                "complete -F _udocker udocker\n")
            return self.STATUS_OK
        if shell == "zsh":
            Msg().out(
                "#compdef udocker\n"
                "_udocker() {\n"
                "    local cur=\"${words[CURRENT]}\"\n"
                "    local -a typed out cands\n"
                "    local reply\n"
                "    typed=(\"${(@)words[2,CURRENT-1]}\")\n"
                "    out=(\"${(@f)$(\"${words[1]}\" __complete"
                " \"--word=$cur\" \"${(@)typed}\" 2>/dev/null)}\")\n"
                "    (( ${#out} )) || return\n"
                "    reply=\"${out[-1]}\"\n"
                "    cands=(\"${(@)out[1,-2]}\")\n"
                "    if [[ \"$reply\" == \":0\" ]]; then\n"
                "        _files\n"
                "    elif (( ${#cands} )); then\n"
                "        compadd -a cands\n"
                "    fi\n"
                "}\n"
                "compdef _udocker udocker\n")
            return self.STATUS_OK
        if shell == "fish":
            Msg().out(
                "function __udocker_complete\n"
                "    set -l tokens (commandline -opc)\n"
                "    set -l current (commandline -ct)\n"
                "    $tokens[1] __complete \"--word=$current\" "
                "$tokens[2..-1] 2>/dev/null | string match -rv '^:'\n"
                "end\n"
                "complete -c udocker -f -a '(__udocker_complete)'\n")
            return self.STATUS_OK
        Msg().err("Error: completion requires bash, zsh or fish")
        return self.STATUS_ERROR

    @staticmethod
    def _parse_cpuset(text):
        """Parse the docker cpuset syntax: 0-3,5 -> {0, 1, 2, 3, 5}"""
        cpus = set()
        for part in str(text).split(","):
            part = part.strip()
            if not part:
                continue
            (start, separator, end) = part.partition("-")
            try:
                first = int(start)
                last = int(end) if separator else first
            except ValueError:
                raise ValueError("invalid cpuset: %s" % text)
            if first < 0 or last < first or \
                    last >= (os.cpu_count() or 1):
                raise ValueError("invalid cpuset: %s" % text)
            cpus.update(range(first, last + 1))
        if not cpus:
            raise ValueError("invalid cpuset: %s" % text)
        return cpus

    @staticmethod
    def _update_changes(cmdp):
        """Validate the docker update options, return (changes, error)"""
        changes = {}
        memory = cmdp.get("-m=") or cmdp.get("--memory=")
        if memory:
            try:
                changes["memory"] = ulimits_util.parse_size(memory)
            except ValueError as error:
                return changes, "invalid --memory: %s" % error
        swap = cmdp.get("--memory-swap=")
        if swap not in (None, False, ""):
            if str(swap).strip() != "-1":
                return changes, (
                    "invalid --memory-swap: %s: finite swap limits need"
                    " cgroup delegation, only -1 (unlimited) is available"
                    " rootless" % swap)
            changes["memory_swap"] = -1
        pids = cmdp.get("--pids-limit=")
        if pids:
            try:
                count = int(pids)
            except (TypeError, ValueError):
                return changes, "invalid --pids-limit: %s" % pids
            if count <= 0 and count != -1:
                return changes, "invalid --pids-limit: %s" % pids
            changes["pids"] = count
        cpus = cmdp.get("--cpus=")
        if cpus:
            try:
                value = float(cpus)
            except (TypeError, ValueError):
                return changes, "invalid --cpus: %s" % cpus
            if value <= 0:
                return changes, "invalid --cpus: %s" % cpus
            changes["cpus"] = value
        period = cmdp.get("--cpu-period=")
        quota = cmdp.get("--cpu-quota=")
        if quota:
            try:
                quota_us = int(quota)
                period_us = int(period) if period else 100000
            except (TypeError, ValueError):
                return changes, "invalid --cpu-quota: %s" % quota
            if period_us <= 0:
                return changes, "invalid --cpu-period: %s" % period
            if quota_us > 0:
                if changes.get("cpus"):
                    return changes, "conflicting --cpus and --cpu-quota"
                changes["cpus"] = float(quota_us) / period_us
        shares = cmdp.get("-c=") or cmdp.get("--cpu-shares=")
        if shares:
            try:
                value = int(shares)
            except (TypeError, ValueError):
                return changes, "invalid --cpu-shares: %s" % shares
            if value < 0 or value > 262144:
                return changes, "invalid --cpu-shares: %s" % shares
            changes["cpu_shares"] = value
        cpuset = cmdp.get("--cpuset-cpus=")
        if cpuset:
            try:
                UdockerCLI._parse_cpuset(cpuset)
            except ValueError as error:
                return changes, str(error)
            changes["cpuset"] = str(cpuset).strip()
        restart = cmdp.get("--restart=")
        if restart:
            if not UdockerCLI._valid_restart_policy(restart):
                return changes, "invalid --restart policy: %s" % restart
            changes["restart"] = str(restart).strip().lower()
        return changes, ""

    @staticmethod
    def _prlimit_tree(tree, name, value, flag):
        """Lower one soft rlimit on every process of the container tree"""
        for pid in tree:
            try:
                (dummy, hard) = ulimits_util.prlimit(pid, name)
                if value > hard:
                    return ["%s above the hard limit of the running"
                            " container; run it again with the new value"
                            % flag]
                ulimits_util.prlimit(pid, name, soft=value)
            except (ValueError, OSError) as error:
                return ["%s: %s" % (flag, error)]
        return []

    @staticmethod
    def _prlimit_pids(tree, value):
        """Lower the process budget of the whole container tree"""
        offset = 0
        for pid in tree:
            try:
                offset += len(os.listdir("/proc/%d/task" % pid))
            except OSError:
                pass
        for pid in tree:
            try:
                (dummy, hard) = ulimits_util.prlimit(pid, "nproc")
                soft = hard if value == -1 else value + offset
                if soft > hard:
                    return ["--pids-limit above the hard limit of the"
                            " running container; run it again with the new"
                            " value"]
                ulimits_util.prlimit(pid, "nproc", soft=soft)
            except (ValueError, OSError) as error:
                return ["--pids-limit: %s" % error]
        return []

    @staticmethod
    def _nice_tree(tree, shares):
        """Apply a CPU weight change as a niceness change"""
        value = int(shares) or 1024
        ratio = min(value, 1024) / 1024.0
        nice = int(round(19 * (1.0 - ratio)))
        for pid in tree:
            try:
                os.setpriority(os.PRIO_PROCESS, pid, nice)
            except OSError:
                return ["--cpu-shares: raising the running priority needs"
                        " root; run the container again with the new value"]
        return []

    @staticmethod
    def _cpuset_live(tree, cpuset):
        """Restrict the CPUs of the running container tree"""
        try:
            cpus = UdockerCLI._parse_cpuset(cpuset)
        except ValueError as error:
            return [str(error)]
        setter = getattr(os, "sched_setaffinity", None)
        if setter is None:
            return ["--cpuset-cpus: not supported on this system"]
        for pid in tree:
            try:
                setter(pid, cpus)
            except OSError as error:
                return ["--cpuset-cpus: %s" % error]
        return []

    @staticmethod
    def _cpus_live(container_dir, value):
        """Replace the quota of a running CPU limiter"""
        path = os.path.join(container_dir, cpulimit.QUOTA_NAME)
        if not os.path.exists(path):
            return ["--cpus: the container was started without a CPU limit;"
                    " it applies on the next start"]
        try:
            with open(path, "w") as filep:
                filep.write(str(value))
        except (IOError, OSError) as error:
            return ["--cpus: %s" % error]
        return []

    def _apply_updates_live(self, container_id, container_dir, changes):
        """Apply changes to the running container.

        Returns (errors, notes, applied): errors stopped a change from being
        applied and it must not be saved (a monitor restart could not apply
        it either), notes are informational, applied is the set of keys that
        are safe to persist.
        """
        applied = set(changes)
        if not supervisor.is_running(container_dir):
            return ([], [], applied)
        state = supervisor.read_state(container_dir)
        try:
            pid = int(state.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid <= 0:
            return ([], [], applied)
        if self._is_runc_mode(container_id):
            return ([], ["Rn resource limits are part of the OCI spec and"
                         " apply on the next start"], applied)
        tree = extras.proc_tree(extras.scan_procs(), pid)
        errors = []
        notes = []
        attempts = (
            ("memory", self._prlimit_tree(tree, "as", changes["memory"],
                                          "--memory")
             if "memory" in changes else []),
            ("pids", self._prlimit_pids(tree, changes["pids"])
             if "pids" in changes else []),
            ("cpu_shares", self._nice_tree(tree, changes["cpu_shares"])
             if "cpu_shares" in changes else []),
            ("cpuset", self._cpuset_live(tree, changes["cpuset"])
             if "cpuset" in changes else []),
        )
        for (key, problems) in attempts:
            if problems:
                applied.discard(key)
                errors += problems
        if "cpus" in changes:
            cpus_errors = self._cpus_live(container_dir, changes["cpus"])
            if cpus_errors and "without a CPU limit" in cpus_errors[0]:
                notes += ["--cpus starts limiting on the next start"]
            elif cpus_errors:
                applied.discard("cpus")
                errors += cpus_errors
        return (errors, notes, applied)

    def do_update(self, cmdp):
        """
        update: update configuration of one or more containers
        update [options] <container-id-or-name> [<container-id-or-name>]
        -m, --memory=<size>         :Memory limit
        --memory-swap=-1            :Swap limit equal to memory plus swap: -1 enables unlimited swap
        --pids-limit=<n>            :Tune container pids limit (-1 unlimited)
        --cpus=<n>                  :Number of CPUs
        --cpu-period=<us>           :CPU CFS period used with --cpu-quota
        --cpu-quota=<us>            :CPU bandwidth quota between periods
        --cpuset-cpus=<1,2,3-4>    :CPUs in which to allow execution
        -c, --cpu-shares=<n>        :CPU shares (relative weight)
        --restart=<policy>          :Restart policy when the container exits
        """
        cmdp.move_options_front({
            "-m": True, "--memory": True, "--memory-swap": True,
            "--pids-limit": True,
            "--cpus": True, "--cpuset-cpus": True, "-c": True,
            "--cpu-shares": True, "--restart": True,
            "--cpu-period": True, "--cpu-quota": True,
        })
        changes, error = self._update_changes(cmdp)
        names = cmdp.get("P*")
        if cmdp.missing_options():               # syntax error
            return self.STATUS_ERROR
        if not names:
            Msg().err("Error: must specify at least one container")
            return self.STATUS_ERROR
        if error:
            Msg().err("Error:", error)
            return self.STATUS_ERROR
        if not changes:
            Msg().err("Error: no resource option given")
            return self.STATUS_ERROR
        status = self.STATUS_OK
        for name in names:
            container_id = self._resolve_container(name, "update")
            if not container_id:
                status = self.STATUS_ERROR
                continue
            container_dir = self.localrepo.cd_container(container_id)
            if not container_dir:
                Msg().err("Error: container not found:", name)
                status = self.STATUS_ERROR
                continue
            (errors, notes, applied) = self._apply_updates_live(
                container_id, container_dir, changes)
            saved = {key: changes[key] for key in changes if key in applied}
            if saved:
                supervisor.write_update(container_dir, saved)
            for note in notes:
                Msg().out("Warning:", note, l=Msg.WAR)
            for problem in errors:
                Msg().err("Error:", problem)
            if errors:
                status = self.STATUS_ERROR
                continue
            Msg().out(name)
        return status

    def do_help(self, cmdp):
        """
        Print help information
        """
        cmdp.get("help", "CMD")
        Msg().out(help_page.top(PROGRAM_NAME))
        return self.STATUS_OK

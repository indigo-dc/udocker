# -*- coding: utf-8 -*-
"""Implements most of the command line interface."""

import os
import sys
from udocker import compose
from udocker import compat
from udocker import help as help_page
from udocker.msg import Msg
from udocker.cmdparser import CmdParser
from udocker.config import Config
from udocker.container.localrepo import LocalRepository
from udocker.cli import PROGRAM_NAME, UdockerCLI
from udocker.cli import DOCKER_ARITY, docker_flag_error
from udocker.cli import docker_usage_error


# docker command groups and their udocker equivalents. The group syntax is
# rewritten before parsing, so every flag of the target command keeps working.
COMPAT_GROUPS = {
    "container": {
        "ls": ["ps"], "list": ["ps"], "ps": ["ps"],
        "run": ["run"], "create": ["create"], "start": ["start"],
        "stop": ["stop"], "restart": ["restart"], "kill": ["kill"],
        "rm": ["rm"], "remove": ["rm"], "exec": ["exec"],
        "logs": ["logs"], "inspect": ["inspect"], "top": ["top"],
        "stats": ["stats"], "port": ["port"], "diff": ["diff"],
        "wait": ["wait"], "commit": ["commit"], "cp": ["cp"],
        "export": ["export"], "attach": ["attach"],
        "rename": ["rename"], "pause": ["pause"],
        "update": ["update"], "prune": ["container-prune"],
        "unpause": ["unpause"],
    },
    "image": {
        "ls": ["images"], "list": ["images"], "pull": ["pull"],
        "push": ["push"], "rm": ["rmi"], "remove": ["rmi"],
        "tag": ["tag"], "inspect": ["inspect"],
        "history": ["history"], "save": ["save"], "load": ["load"],
        "import": ["import"], "export": ["export"],
        "build": ["build"], "prune": ["image", "prune"],
        "manifest": ["manifest"],
    },
    "system": {
        "df": ["system", "df"], "prune": ["system", "prune"],
        "info": ["info"], "events": ["events"],
    },
}


# docker commands that only exist with a daemon/swarm, and the commands that
# need a pty relay udocker does not have.  They fail with an explicit message
# instead of the generic "invalid command".
DAEMON_ONLY = {
    "swarm": "the swarm manager needs a Docker daemon",
    "service": "swarm services need a Docker daemon",
    "stack": "swarm stacks need a Docker daemon",
    "secret": "swarm secrets need a Docker daemon",
    "config": "swarm configs need a Docker daemon",
    "node": "swarm nodes need a Docker daemon",
    "context": "docker contexts need a Docker daemon",
    "plugin": "docker plugins need a daemon and root",
    "checkpoint": "checkpointing needs CRIU and root",
    "builder": "buildx builders need a Docker daemon",
}

# short options that are always boolean, safe to split out of a combined
# group such as -aq or -it
SHORT_FLAGS = "aqitdmslDPTV"


def expand_short_flags(argv):
    """Expand combined boolean short options: -aq -> -a -q"""
    result = [argv[0]]
    command_seen = False
    options_region = False
    for token in argv[1:]:
        if not command_seen:
            result.append(token)
            if not token.startswith("-"):
                command_seen = True
                options_region = True
            continue
        combined = (options_region and token.startswith("-") and
                    not token.startswith("--") and len(token) > 2 and
                    "=" not in token and
                    all(char in SHORT_FLAGS for char in token[1:]))
        if combined:
            result.extend("-" + char for char in token[1:])
            continue
        result.append(token)
        if options_region and not token.startswith("-"):
            options_region = False
    return result


def expand_compat_argv(argv):
    """Rewrite docker group syntax, e.g. 'container ls', to udocker commands"""
    for index in range(1, len(argv)):
        token = argv[index]
        if token.startswith("-"):
            continue
        group = COMPAT_GROUPS.get(token)
        if group is None:
            return argv
        if index + 1 >= len(argv):
            return argv
        subcmd = argv[index + 1]
        if subcmd in ("-h", "--help", "help"):
            return argv[:index] + ["help", token]
        target = group.get(subcmd)
        if target is None:
            return argv
        return argv[:index] + target + argv[index + 2:]
    return argv


class UMain(object):
    """These methods correspond directly to the commands that can
    be invoked via the command line interface.
    """

    STATUS_OK = 0
    STATUS_ERROR = 1

    GLOBAL_FLAGS = ("-D", "--debug", "-q", "--quiet", "--insecure",
                    "--repo=", "--config=", "-V", "-v",
                    "--version", "--help", "-h")
    PATH_FLAGS = ("--repo", "--config", "--file", "--env-file",
                  "--volume", "--mount", "--cidfile", "--label-file",
                  "--iidfile", "--output", "--project-directory")
    PATH_FLAG_WORDS = ("-o", "--output", "--file", "--env-file",
                       "--volume", "-v", "--mount", "--cidfile",
                       "--label-file", "--iidfile", "--project-directory")
    CONTAINER_ARGS = ("attach", "clone", "commit", "cp", "diff", "exec",
                      "export", "inspect", "kill", "logs", "name", "pause",
                      "port", "protect", "rename", "restart", "rm",
                      "rmname", "start", "stats", "stop", "top", "unpause",
                      "unprotect", "update", "wait")
    IMAGE_ARGS = ("create", "history", "import", "inspect", "manifest",
                  "pull", "push", "rmi", "run", "save", "tag", "verify")
    ONE_CONTAINER = ("attach", "clone", "commit", "diff", "exec", "export",
                     "name", "port", "rename", "rmname", "top", "update")
    ONE_IMAGE = ("create", "history", "pull", "push", "save", "tag",
                 "verify")
    EXECMODES = ("P1", "P2", "F1", "F2", "F3", "F4", "R1", "R2", "R3",
                 "S1")
    NO_FILE_COMPLETION = 4
    FILE_COMPLETION = 0
    COMPOSE_NO_SERVICE_PAGES = ("cp", "ls", "version", "volumes")
    COMPOSE_ONE_SERVICE = ("commit", "exec", "export", "port", "run")

    COMMAND_METHODS = {
        "search": "do_search", "help": "do_help",
        "images": "do_images", "pull": "do_pull",
        "create": "do_create", "ps": "do_ps",
        "run": "do_run", "version": "do_version",
        "rmi": "do_rmi", "mkrepo": "do_mkrepo",
        "import": "do_import", "load": "do_load",
        "export": "do_export", "clone": "do_clone",
        "protect": "do_protect", "rm": "do_rm",
        "name": "do_name", "rmname": "do_rmname",
        "verify": "do_verify", "logout": "do_logout",
        "unprotect": "do_unprotect", "rename": "do_rename",
        "showconf": "do_showconf", "save": "do_save",
        "inspect": "do_inspect", "login": "do_login",
        "setup": "do_setup", "install": "do_install",
        "tag": "do_tag", "manifest": "do_manifest",
        "build": "do_build", "commit": "do_commit",
        "history": "do_history", "cp": "do_cp",
        "push": "do_push", "start": "do_start",
        "stop": "do_stop", "restart": "do_restart",
        "kill": "do_kill", "exec": "do_exec",
        "attach": "do_attach",
        "logs": "do_logs", "wait": "do_wait",
        "top": "do_top", "stats": "do_stats",
        "diff": "do_diff", "port": "do_port",
        "system": "do_system", "image": "do_image",
        "prune": "do_prune", "compose": "do_compose",
        "volume": "do_volume", "info": "do_info",
        "network": "do_network", "events": "do_events",
        "update": "do_update",
        "container-prune": "do_container_prune",
        "completion": "do_completion",
        "pause": "do_pause", "unpause": "do_unpause",
    }

    def __init__(self, argv):
        """Initialize variables of the class"""
        self.argv = argv
        self.cmdp = None
        self.local = None
        self.cli = None

    def _prepare_exec(self):
        """Prepare configuration, parse and execute the command line"""
        self.cmdp = CmdParser()
        self.cmdp.parse(self.argv)
        if os.geteuid() == 0:
            Msg().err("Error: do not run as root: udocker is rootless only")
            sys.exit(self.STATUS_ERROR)

        if self.cmdp.get("--config=", "GEN_OPT"):
            conf_file = self.cmdp.get("--config=", "GEN_OPT")
            Config().getconf(conf_file)
        else:
            Config().getconf()

        if (self.cmdp.get("--debug", "GEN_OPT") or
                self.cmdp.get("-D", "GEN_OPT")):
            Config.conf['verbose_level'] = Msg.DBG
        elif (self.cmdp.get("--quiet", "GEN_OPT") or
              self.cmdp.get("-q", "GEN_OPT")):
            Config.conf['verbose_level'] = Msg.MSG
        Msg().setlevel(Config.conf['verbose_level'])

        if self.cmdp.get("--insecure", "GEN_OPT"):
            Config.conf['http_insecure'] = True

        topdir = self.cmdp.get("--repo=", "GEN_OPT")
        repo_given = bool(topdir)
        if topdir:  # override repo root tree
            topdir = os.path.expandvars(os.path.expanduser(topdir))
            Config.conf['topdir'] = topdir
        self.local = LocalRepository()
        # informational commands never need the repository (docker --version
        # and docker info work without any daemon state either)
        help_request = (self.cmdp.get("--help", "CMD_OPT") or
                        (self.cmdp.get("-h", "CMD_OPT") and
                         self.cmdp.get("", "CMD") not in ("run", "create")))
        informational = (help_request or
                         self.cmdp.get("", "CMD") in
                         ("version", "info", "help") or
                         self.cmdp.get("-V", "GEN_OPT") or
                         self.cmdp.get("-v", "GEN_OPT") or
                         self.cmdp.get("--version", "GEN_OPT") or
                         self.cmdp.get("-h", "GEN_OPT") or
                         self.cmdp.get("--help", "GEN_OPT"))
        if not self.local.is_repo() and not informational:
            topdir = Config.conf['topdir']
            occupied = []
            if repo_given and os.path.isdir(topdir):
                try:
                    occupied = os.listdir(topdir)
                except OSError:
                    occupied = []
            if occupied:  # an existing directory that is not a repository
                Msg().err("Error: invalid udocker repository:", topdir)
                sys.exit(self.STATUS_ERROR)
            Msg().out("Info: creating repo: " + topdir, l=Msg.INF)
            if not self.local.create_repo():
                Msg().err("Error: cannot create udocker repository:", topdir)
                sys.exit(self.STATUS_ERROR)

        self.cli = UdockerCLI(self.local)

    def _command_docstrings(self):
        """Help text of every command, used to derive its flags"""
        docstrings = {}
        for (name, method) in self.COMMAND_METHODS.items():
            function = getattr(UdockerCLI, method, None)
            docstrings[name] = (function.__doc__ or "") if function else ""
        return docstrings

    @staticmethod
    def _usage_subcommands(group, docstring):
        """Subcommands listed in the usage lines of a group help text"""
        found = []
        for line in (docstring or "").splitlines():
            words = line.strip().split()
            if len(words) < 2 or words[0] != group:
                continue
            for sub in words[1].split("|"):
                if sub[:1].isalpha() and sub not in found:
                    found.append(sub)
        return found

    def _completion_groups(self, docstrings):
        """Group -> {subcommand: command owning its flags and arguments}"""
        groups = {}
        for (group, table) in COMPAT_GROUPS.items():
            groups[group] = {sub: target[0] for (sub, target) in
                             table.items()}
            for sub in self._usage_subcommands(group,
                                               docstrings.get(group, "")):
                groups[group].setdefault(sub, group)
        for group in ("volume", "network", "manifest"):
            groups[group] = {sub: group for sub in
                             self._usage_subcommands(
                                 group, docstrings.get(group, ""))}
        groups["compose"] = {page: "compose" for page in compose.HANDLERS}
        return groups

    @staticmethod
    def _usage_flags(docstring):
        """Option names listed at the start of the help lines"""
        flags = []
        for line in (docstring or "").splitlines():
            text = line.strip()
            if not text.startswith("-"):
                continue
            for part in text.split(":", 1)[0].split(","):
                words = part.strip().split("=", 1)[0].split()
                if not words:
                    continue
                name = words[0]
                if name.startswith("-") and name.strip("-") and \
                        name not in flags:
                    flags.append(name)
        return flags

    @staticmethod
    def _compose_flags(page):
        """Flags of one docker compose command page"""
        flags = ["--help", "-h"]
        flags.extend(sorted(compose.DOCKER_OPTIONS[""]))
        flags.extend(sorted(compose.SHORT_ALIASES[""]))
        aliases = compose.SHORT_ALIASES.get(page, {})
        table = compose.DOCKER_OPTIONS.get(page, {})
        for name in sorted(table) + sorted(aliases):
            long_name = aliases.get(name, name)
            if (page, long_name) in compose.ROOT_ONLY_OPTIONS or \
                    (page, long_name) in compose.NOT_APPLICABLE_OPTIONS:
                continue
            flags.append(name)
        return flags

    def _command_flags(self, command, page, docstrings):
        """Flags offered for a command, including --help"""
        if command == "compose":
            return self._compose_flags(page)
        flags = ["--help", "-h"]
        flags.extend(self._usage_flags(docstrings.get(command, "")))
        if command == "create":
            for flag in self._usage_flags(docstrings.get("run", "")):
                if flag not in flags:
                    flags.append(flag)
        return flags

    @staticmethod
    def _matching(items, prefix):
        """Candidates that start with the typed word, order preserved"""
        found = []
        for item in items:
            if item.startswith(prefix) and item not in found:
                found.append(item)
        return found

    def _command_names(self):
        """Top level commands that make sense on the command line"""
        names = set(self.COMMAND_METHODS)
        names.update(COMPAT_GROUPS)
        names.discard("container-prune")
        return sorted(names)

    @staticmethod
    def _container_names(repo):
        """Container names and ids for completion"""
        names = []
        if repo is None:
            return names
        for (container_id, dummy, aliases) in \
                repo.get_containers_list(False):
            names.extend(aliases or [])
            names.append(container_id)
            names.append(container_id[:12])
        return names

    @staticmethod
    def _image_names(repo):
        """Image references for completion"""
        names = []
        if repo is None:
            return names
        for (imagerepo, tag) in repo.get_imagerepos():
            names.append(imagerepo + ":" + tag)
            names.append(imagerepo)
        return names

    @staticmethod
    def _split_command(typed):
        """Split the typed words into the command and its arguments"""
        skip = ("-D", "--debug", "-q", "--quiet", "--insecure",
                "-V", "--version", "-h", "--help")
        index = 0
        while index < len(typed):
            word = typed[index]
            if word in skip or word.startswith("--repo=") or \
                    word.startswith("--config="):
                index += 1
                continue
            return (word, typed[index + 1:])
        return ("", [])

    def _argument_candidates(self, command, page, rest, current, repo):
        """Positional candidates of one command"""
        args = [word for word in rest if not word.startswith("-")]
        if command == "build":
            return ([], self.FILE_COMPLETION)
        if command == "import":
            if args:
                names = self._image_names(repo)
                return (self._matching(names, current),
                        self.NO_FILE_COMPLETION)
            return ([], self.FILE_COMPLETION)
        if command == "cp":
            names = self._container_names(repo)
            return (self._matching(names, current),
                    self.FILE_COMPLETION)
        if command == "load":
            if rest and rest[-1] in ("-i", "--input"):
                return ([], self.FILE_COMPLETION)
            return ([], self.NO_FILE_COMPLETION)
        if command == "volume":
            if page in ("inspect", "rm"):
                names = repo.get_volumes_list() if repo else []
                return (self._matching(names, current),
                        self.NO_FILE_COMPLETION)
            return ([], self.NO_FILE_COMPLETION)
        if command == "network":
            if page in ("inspect", "rm"):
                return (self._matching(UdockerCLI.NETWORKS, current),
                        self.NO_FILE_COMPLETION)
            return ([], self.NO_FILE_COMPLETION)
        if command == "manifest":
            names = self._image_names(repo)
            return (self._matching(names, current),
                    self.NO_FILE_COMPLETION)
        if command == "inspect":
            names = self._container_names(repo) + self._image_names(repo)
            return (self._matching(names, current),
                    self.NO_FILE_COMPLETION)
        if command in ("protect", "unprotect"):
            names = self._container_names(repo) + self._image_names(repo)
            return (self._matching(names, current),
                    self.NO_FILE_COMPLETION)
        if command == "run":
            names = self._image_names(repo) + self._container_names(repo)
            if any(arg in names for arg in args):
                return ([], self.NO_FILE_COMPLETION)
            return (self._matching(names, current),
                    self.NO_FILE_COMPLETION)
        if command in self.IMAGE_ARGS:
            names = self._image_names(repo)
            if command in self.ONE_IMAGE and any(arg in names
                                                 for arg in args):
                return ([], self.NO_FILE_COMPLETION)
            return (self._matching(names, current),
                    self.NO_FILE_COMPLETION)
        if command in self.CONTAINER_ARGS:
            names = self._container_names(repo)
            if command in self.ONE_CONTAINER and any(arg in names
                                                     for arg in args):
                return ([], self.NO_FILE_COMPLETION)
            return (self._matching(names, current),
                    self.NO_FILE_COMPLETION)
        return ([], self.NO_FILE_COMPLETION)

    def _compose_services(self, args, page, rest, current):
        """Service arguments of one compose command page"""
        if page in self.COMPOSE_NO_SERVICE_PAGES:
            return ([], self.NO_FILE_COMPLETION)
        try:
            names = compose.completion_services(args)
        except (compose.ComposeError, IOError, OSError):
            return ([], self.NO_FILE_COMPLETION)
        if page == "scale":
            return (self._matching([name + "=" for name in names], current),
                    self.NO_FILE_COMPLETION)
        if page in self.COMPOSE_ONE_SERVICE:
            words = [word for word in rest if not word.startswith("-")]
            if any(word in names for word in words):
                directive = (self.FILE_COMPLETION if page in ("exec", "run")
                             else self.NO_FILE_COMPLETION)
                return ([], directive)
        return (self._matching(names, current), self.NO_FILE_COMPLETION)

    def _completion_candidates(self, typed, current, repo, docstrings,
                               groups):
        """Candidates and the shell directive for one completion request"""
        (command, rest) = self._split_command(typed)
        if not command:
            if current.startswith("-"):
                return (self._matching(self.GLOBAL_FLAGS, current),
                        self.NO_FILE_COMPLETION)
            return (self._matching(self._command_names(), current),
                    self.NO_FILE_COMPLETION)
        page = ""
        compose_args = rest
        if command in groups:
            index = 0
            while index < len(rest):
                if rest[index] in groups[command]:
                    break
                index += 1
            if index >= len(rest):
                last = rest[-1] if rest else ""
                if command == "compose" and last in ("-f", "--file"):
                    return ([], self.FILE_COMPLETION)
                if current.startswith("-"):
                    if command == "compose":
                        flags = self._compose_flags("")
                    else:
                        flags = ("--help", "-h")
                    return (self._matching(flags, current),
                            self.NO_FILE_COMPLETION)
                return (self._matching(groups[command], current),
                        self.NO_FILE_COMPLETION)
            page = rest[index]
            rest = rest[:index] + rest[index + 1:]
            command = groups[command].get(page, "")
            if not command:
                return ([], self.NO_FILE_COMPLETION)
        if command == "compose" and not current.startswith("-"):
            return self._compose_services(compose_args, page, rest, current)
        if command not in self.COMMAND_METHODS:
            return ([], self.NO_FILE_COMPLETION)
        if command == "completion" and not rest:
            return (self._matching(("bash", "zsh", "fish"), current),
                    self.NO_FILE_COMPLETION)
        if current.startswith("--execmode="):
            value = current.split("=", 1)[1]
            return (["--execmode=" + mode for mode in self.EXECMODES
                     if mode.startswith(value)], self.NO_FILE_COMPLETION)
        for flag in self.PATH_FLAGS:
            if current.startswith(flag + "="):
                return ([], self.FILE_COMPLETION)
        last = rest[-1] if rest else ""
        if last in self.PATH_FLAG_WORDS or \
                (command == "compose" and last == "-f"):
            return ([], self.FILE_COMPLETION)
        if current.startswith("-"):
            flags = self._command_flags(command, page, docstrings)
            return (self._matching(flags, current),
                    self.NO_FILE_COMPLETION)
        return self._argument_candidates(command, page, rest, current, repo)

    def _complete(self, argv):
        """Print shell completion candidates for the typed command line"""
        current = ""
        if argv and argv[0].startswith("--word="):
            current = argv[0][len("--word="):]
            argv = argv[1:]
        Config().getconf()
        for word in argv:
            if word.startswith("--repo="):
                Config.conf['topdir'] = os.path.expandvars(
                    os.path.expanduser(word.split("=", 1)[1]))
        local = LocalRepository()
        repo = local if local.is_repo() else None
        docstrings = self._command_docstrings()
        groups = self._completion_groups(docstrings)
        (items, directive) = self._completion_candidates(
            list(argv), current, repo, docstrings, groups)
        for item in items:
            Msg().out(item)
        Msg().out(":%d" % directive)
        return self.STATUS_OK

    @staticmethod
    def _command_token(argv):
        """First token that is not an option, the command name"""
        for token in argv[1:]:
            if token and not token.startswith("-"):
                return token
        return ""

    def _command_docstring(self, command):
        """Docstring of the method that implements the command"""
        method = self.COMMAND_METHODS.get(command)
        return (getattr(UdockerCLI, method).__doc__ or "") if method else ""

    def _check_arity(self):
        """docker's wrong argument count block, before any setup

        Runs before the repository exists and before the tools install, so a
        mistyped command line never creates state. The check is skipped when
        the line has an option the docstring does not describe: the later
        parse reports that as a flag error instead.
        """
        command = self._command_token(self.argv)
        arity = DOCKER_ARITY.get(command)
        if arity is None or "--help" in self.argv or "-h" in self.argv:
            return None
        (values, booleans) = help_page.option_kinds(
            self._command_docstring(command))
        tokens = self.argv[self.argv.index(command) + 1:]
        for token in tokens:
            if token.startswith("-") and token != "-" and \
                    token.split("=", 1)[0] not in values | booleans:
                return None
        parser = CmdParser()
        parser.parse(self.argv)
        if values:
            parser.declare_options(" ".join(flag + "="
                                            for flag in sorted(values)))
        argument_count = len(parser.get("P*") or [])
        (minimum, maximum) = arity
        if argument_count < minimum:
            docker_usage_error(command, minimum, maximum)
            return self.STATUS_ERROR
        if maximum is not None and argument_count > maximum:
            docker_usage_error(command, minimum, maximum)
            return self.STATUS_ERROR
        return None

    def _unknown_flag(self, flag):
        """Print docker's unknown flag block and return its exit status"""
        command = self.cmdp.get("", "CMD")
        try:
            command_index = self.argv.index(command)
        except ValueError:
            command_index = 0
        try:
            flag_index = self.argv.index(flag)
        except ValueError:
            flag_index = command_index
        docker_flag_error(command, flag,
                          not command or flag_index < command_index)
        return 125

    @staticmethod
    def _command_aliases(command):
        """Group forms of a command, e.g. container ls for ps"""
        aliases = []
        for (group, table) in COMPAT_GROUPS.items():
            for (sub, target) in table.items():
                if target == [command]:
                    aliases.append(group + " " + sub)
        return aliases

    def _help_page(self, command):
        """docker-style help page of one command or group"""
        if command in help_page.GROUPS:
            return help_page.group(PROGRAM_NAME, command)
        if command == "compose":
            docstring = compose.do_compose.__doc__
            return help_page.command(PROGRAM_NAME, command, docstring,
                                     self._command_aliases(command))
        method = self.COMMAND_METHODS.get(command)
        docstring = getattr(UdockerCLI, method).__doc__ if method else ""
        return help_page.command(PROGRAM_NAME, command, docstring,
                                 self._command_aliases(command))

    def _help(self, cmdp):
        """docker help <command> or help <group> <page> prints that page"""
        topic = [str(item) for item in (cmdp.get("P*") or [])]
        if not topic:
            return self.cli.do_help(cmdp)
        if len(topic) > 1 and topic[0] in COMPAT_GROUPS:
            target = COMPAT_GROUPS[topic[0]].get(topic[1])
            if target:
                topic = list(target) + topic[2:]
        if topic[0] in help_page.GROUPS or topic[0] in self.COMMAND_METHODS:
            Msg().out(self._help_page(topic[0]))
            return self.STATUS_OK
        Msg().err("unknown help topic: %s" % " ".join(topic))
        return self.STATUS_ERROR

    def execute(self):
        """Command parsing and selection"""
        if self.argv[1:2] == ["__complete"]:
            return self._complete(self.argv[2:])
        if "--help" not in self.argv:
            self.argv, refusal, page = compat.rewrite(self.argv)
            if refusal:
                Msg().err("Error:", refusal)
                if page in ("run", "create", "container run",
                            "container create"):
                    return 125
                return self.STATUS_ERROR
        self.argv = expand_short_flags(expand_compat_argv(self.argv))
        status = self._check_arity()
        if status is not None:
            return status
        self._prepare_exec()
        cmds = {name: getattr(self.cli, method)
                for (name, method) in self.COMMAND_METHODS.items()}

        command = self.cmdp.get("", "CMD")
        if ((len(self.argv) == 1) or
                self.cmdp.get("-h", "GEN_OPT") or
                self.cmdp.get("--help", "GEN_OPT")):
            return self.cli.do_help(self.cmdp)

        if (self.cmdp.get("-V", "GEN_OPT") or
                self.cmdp.get("-v", "GEN_OPT") or
                self.cmdp.get("--version", "GEN_OPT")):
            return self.cli.do_version(self.cmdp)

        if not command:
            missing = self.cmdp.missing_options()
            unknown_flags = [str(item) for item in missing
                             if str(item).startswith("-")]
            if unknown_flags:
                return self._unknown_flag(unknown_flags[0])
            if missing:
                Msg().err("Error: syntax error at: %s" % " ".join(missing))
                return self.STATUS_ERROR

        if command == "help":
            return self._help(self.cmdp)
        if command in cmds:
            if self.cmdp.get("--help", "CMD_OPT") or (
                    command not in ("run", "create") and
                    self.cmdp.get("-h", "CMD_OPT")):
                Msg().out(self._help_page(command))
                return self.STATUS_OK
            if command in ["version", "showconf", "info"]:
                return cmds[command](self.cmdp)
            if command != "install":
                self.cli.do_install(None)
            exit_status = cmds[command](self.cmdp)  # executes command
            usage_error = getattr(self.cli, "usage_error", False)
            if (command == "create" and exit_status == self.STATUS_ERROR and
                    not usage_error):
                exit_status = 125
            elif (command == "run" and exit_status == self.STATUS_ERROR and
                  not getattr(self.cli, "container_started", False) and
                  not usage_error):
                exit_status = 125
            missing = self.cmdp.missing_options()
            unknown_flags = [str(item) for item in missing
                             if str(item).startswith("-")]
            if unknown_flags:
                return self._unknown_flag(unknown_flags[0])
            if missing:
                Msg().err("Error: syntax error at: %s" % " ".join(missing))
                return self.STATUS_ERROR

            return exit_status

        if command in DAEMON_ONLY:
            Msg().err("Error:", command, "is not available rootless:",
                      DAEMON_ONLY[command])
            return self.STATUS_ERROR
        Msg().err("%s: unknown command: %s %s\n\n"
                  "Run '%s --help' for more information" %
                  (PROGRAM_NAME, PROGRAM_NAME, command, PROGRAM_NAME))
        return self.STATUS_ERROR

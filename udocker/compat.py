# -*- coding: utf-8 -*-
"""Drop-in shim for docker options that rootless udocker cannot honour.

Docker users pass options that only make sense with a daemon, cgroups or
privileges.  Rejecting them with a generic "syntax error" breaks scripts for
no reason, so this module rewrites the command line before it is parsed:

* options whose absence does not change what the container does (quiet,
  log-driver, dns options, ...) are dropped silently; host/private ipc and
  pid and --uts on the run pages reach the engine;
* options that would promise limits or privileges the container will not get
  (memory, cpus, privileged, cap-add, ...) abort the command with an explicit
  message, because silently ignoring them means running with a different
  contract than the caller asked for.

The tables follow the docker CLI help; they live here so the shim has no
dependency on anything outside this package. Options that only exist with a
daemon or root are refused per page with a reason, so a script never sees a
generic "unknown flag" for a flag docker itself knows.
"""

import re

# page -> {option: takes_value} dropped from the command line.  takes_value
# is 1 when docker expects an argument (the space separated form is common:
# `--log-driver json`), 0 for plain switches.
IGNORED = {
    "run": {"--quiet": 0, "--detach-keys": 1,
            "--sig-proxy": 0, "--attach": 1, "--annotation": 1,
            "--domainname": 1, "--storage-opt": 1, "--cgroup-parent": 1,
            "--cgroupns": 1, "--log-driver": 1, "--log-opt": 1,
            "--use-api-socket": 0, "--dns-option": 1,
            "--isolation": 1, "--device-cgroup-rule": 1,
            "--volume-driver": 1, "--umask": 1},
    "create": {"--quiet": 0, "--detach-keys": 1,
               "--sig-proxy": 0, "--attach": 1, "--annotation": 1,
               "--domainname": 1, "--storage-opt": 1, "--cgroup-parent": 1,
               "--cgroupns": 1, "--log-driver": 1, "--log-opt": 1,
               "--use-api-socket": 0, "--dns-option": 1,
               "--isolation": 1, "--device-cgroup-rule": 1,
               "--volume-driver": 1, "--umask": 1},
    "build": {"--quiet": 0, "--rm": 0, "--force-rm": 0, "--compress": 0,
              "--squash": 0, "--isolation": 1, "--cgroup-parent": 1,
              "--add-host": 1,
              "--ulimit": 1, "--cpuset-cpus": 1, "--shm-size": 1},
    "exec": {"--detach-keys": 1},
    "start": {},
    "attach": {"--dry-run": 0, "--index": 1},
    "stats": {"--no-trunc": 0},
    "ps": {"--tree": 0},
    "system df": {"--verbose": 0},
    "network ls": {"--no-trunc": 0},
    "network inspect": {"--verbose": 0},
    "prune": {},
    "rm": {"--link": 0},
    "container prune": {},
    "push": {"--quiet": 0},
    "load": {"--quiet": 0},
    "save": {},
    "image load": {"--quiet": 0},
    "image save": {},
    "image push": {"--quiet": 0},
}

# docker flags whose bare form only restates the default udocker already
# implements (--sig-proxy is true by default): dropped when written without
# a value, so that the explicit --flag=value form is the one that is parsed
BARE_NOOP = {
    "attach": ("--sig-proxy",),
    "container attach": ("--sig-proxy",),
}

# pages where the docker resource flags are honoured with the rootless
# mechanisms; the build page stays cgroup-bound and keeps the explicit
# refusal below
RESOURCE_PAGES = ("run", "create", "update", "container run",
                  "container create", "container update")
# pages whose run options udocker parses; namespace and security options
# are honoured only there, other pages keep dropping them as before
RUN_PAGES = ("run", "create", "container run", "container create")
RUN_RESOURCES = ("--memory", "--pids-limit", "--cpus", "--cpu-shares",
                 "--cpu-period", "--cpu-quota")
# pages where --memory-swap=-1 is accepted: rootless swap is unlimited
UPDATE_PAGES = ("update", "container update")

# options that change container semantics: refused with an explanation
REFUSED = (
    (r"^--(memory|memory-swap|memory-reservation|memory-swappiness"
     r"|pids-limit|oom-kill-disable|oom-score-adj"
     r"|device-cgroup-rule)$",
     "resource limits need cgroup delegation"),
    (r"^--(blkio-weight|blkio-weight-device|io-maxbandwidth|io-maxiops"
     r"|device-read-bps|device-write-bps|device-read-iops"
     r"|device-write-iops)$",
     "block IO limits need cgroup delegation"),
    (r"^--(cpus|cpu-shares|cpu-period|cpu-quota|cpu-count|cpu-percent"
     r"|cpu-rt-period|cpu-rt-runtime|cpuset-mems)$",
     "CPU limits need cgroup delegation"),
    (r"^--(privileged|cap-add|group-add|sysctl)$",
     "privileges and capabilities need root"),
    (r"^--init$",
     "an init process needs a bundled init binary; add tini to the image"),
    (r"^--(ip|ip6|mac-address|link|link-local-ip|network-alias)$",
     "container networking is host-only"),

    (r"^--(checkpoint|checkpoint-dir)$", "checkpointing needs CRIU and root"),
)

# page -> {option: reason}: docker flags that a rootless runtime cannot
# honour, refused with the reason instead of the unknown flag error
NETWORK_REASON = "custom networks need root and a network namespace"
SWARM_REASON = "cluster volumes need a Docker swarm"
IMAGE_TREE_REASON = ("multi-platform image trees need manifest lists; "
                     "udocker images are single-platform")
DRIVER_REASON = "volume driver options need a third party volume driver"
CLUSTER_OPTIONS = ("--availability", "--group", "--limit-bytes",
                   "--required-bytes", "--scope", "--secret", "--sharing",
                   "--topology-preferred", "--topology-required", "--type")

REFUSED_PAGES = {
    "images": {"--tree": IMAGE_TREE_REASON},
    "image ls": {"--tree": IMAGE_TREE_REASON},
    "image list": {"--tree": IMAGE_TREE_REASON},
    "network create": dict(
        [(flag, NETWORK_REASON) for flag in (
            "--attachable", "--aux-address", "--config-from", "--config-only",
            "-d", "--driver", "--gateway", "--ingress", "--internal",
            "--ip-range", "--ipam-driver", "--ipam-opt", "--ipv4", "--ipv6",
            "--label", "-o", "--opt", "--scope", "--subnet")]),
    "network connect": dict(
        [(flag, NETWORK_REASON) for flag in (
            "--alias", "--driver-opt", "--gw-priority")]),
    "network prune": {"--filter": "network prune filters are not supported "
                                 "rootless"},
    "volume create": dict(
        [(flag, SWARM_REASON) for flag in CLUSTER_OPTIONS] +
        [("-o", DRIVER_REASON), ("--opt", DRIVER_REASON)]),
    "volume ls": {"-f": "volume filters are not supported yet",
                  "--cluster": SWARM_REASON,
                  "--filter": "volume filters are not supported yet"},
    "volume prune": {"--filter": "volume prune filters are not supported yet"},
    "volume update": {"--availability": "volume update needs cluster volumes"},
}

PAGE_ALIASES = {"container run": "run", "container create": "create"}


def _page_refusal(name, page=""):
    """The explicit refusal of one docker option on one page, or None"""
    table = REFUSED_PAGES.get(PAGE_ALIASES.get(page, page))
    if table is None:
        table = REFUSED_PAGES.get(page)
    if table is None:
        return None
    return table.get(name)


# options accepted only for specific values: anything else is refused
ALLOWED_VALUES = {
    "--network": ("host", "none", "default", "bridge"),
    "--ipc": ("host", "private", "none", "shareable"),
    "--pid": ("host", "private"),
    "--uts": ("host", "private"),
    "--userns": ("host",),
    "--security-opt": ("no-new-privileges", "no-new-privileges:true",
                       "seccomp=unconfined", "apparmor=unconfined",
                       "label=disable"),
}

# short docker options of the tables above (udocker uses some shorts for its
# own options, so the mapping is per command page)
SHORT_TO_LONG = {
    "run": {"-m": "--memory", "-c": "--cpu-shares", "-a": "--attach",
            "-q": "--quiet"},
    "create": {"-m": "--memory", "-c": "--cpu-shares", "-a": "--attach",
               "-q": "--quiet"},
    "build": {"-q": "--quiet", "-m": "--memory", "-c": "--cpu-shares"},
    "update": {"-m": "--memory", "-c": "--cpu-shares"},
    "container update": {"-m": "--memory", "-c": "--cpu-shares"},
}

GROUPS = ("container", "image", "system", "network", "volume", "manifest",
          "builder", "config", "secret", "node", "service", "stack", "swarm",
          "checkpoint", "plugin", "context")


def _command_span(argv):
    """Return (page, index of the first option) for a docker command line."""
    index = 1
    while index < len(argv):
        token = argv[index]
        if token.startswith("-"):
            index += 1
            continue
        page = token
        index += 1
        if token in GROUPS and index < len(argv) and \
                not argv[index].startswith("-"):
            page = token + " " + argv[index]
            index += 1
        return page, index
    return "", len(argv)


GROUP_ALIASES = {
    ("container", "ls"): "ps", ("container", "list"): "ps",
    ("container", "ps"): "ps", ("image", "ls"): "images",
    ("image", "list"): "images", ("system", "df"): "system df",
}


def _tables(page):
    """Return the ignored table for a page, group aliases included."""
    if page in IGNORED:
        return IGNORED[page]
    parts = page.split(" ", 1)
    if len(parts) == 2:
        alias = GROUP_ALIASES.get((parts[0], parts[1]))
        if alias and alias in IGNORED:
            return IGNORED[alias]
        return IGNORED.get(parts[1], {})
    return IGNORED.get(parts[0], {})


def _split(token):
    """Split '--flag=value' into ('--flag', 'value'); value None if absent."""
    if "=" in token:
        name, value = token.split("=", 1)
        return name, value
    return token, None


def rewrite(argv):
    """Rewrite a docker-style command line.

    Returns (argv, refusal, page) where refusal is a message to print before
    exiting with a non-zero status, or None when the line can be parsed as is.
    """
    page, index = _command_span(argv)
    if not page:
        return argv, None, page
    ignored = _tables(page)
    shorts = SHORT_TO_LONG.get(page, {})
    result = list(argv[:index])
    tail = list(argv[index:])
    pos = 0
    while pos < len(tail):
        token = tail[pos]
        if token == "--":                       # end of docker options
            pos += 1
            break
        if not token.startswith("-") or token == "-":
            break
        name, value = _split(token)
        name = shorts.get(name, name)
        reason = _page_refusal(name, page)
        if reason:
            return result, "%s: %s" % (name, reason), page
        if name == "--memory-swap" and page in UPDATE_PAGES:
            # docker accepts the space separated form, including -1
            if value is None and pos + 1 < len(tail):
                result.append(name + "=" + tail[pos + 1])
                pos += 2
            else:
                result.append(token)
                pos += 1
            continue
        if value is None and name in BARE_NOOP.get(page, ()):
            pos += 1
            continue
        if name == "--security-opt" and page in RUN_PAGES:
            # no-new-privileges is applied through prctl/the OCI spec; the
            # other docker values are already the default rootless state
            space_value = value
            if space_value is None and pos + 1 < len(tail) and \
                    not tail[pos + 1].startswith("-"):
                space_value = tail[pos + 1]
            if space_value is not None and \
                    space_value.split(":")[0] == "no-new-privileges":
                result.append("--security-opt=" + space_value)
                pos += 2 if value is None else 1
                continue
        if page in RUN_PAGES and name in ("--ipc", "--pid", "--uts"):
            # host shares the host namespace, private/none keep a new one
            # in the R modes, so the value reaches the engine
            space_value = value
            if space_value is None and pos + 1 < len(tail) and \
                    not tail[pos + 1].startswith("-"):
                space_value = tail[pos + 1]
            if space_value is not None and \
                    space_value.split(",")[0] in ALLOWED_VALUES[name]:
                result.append(name + "=" + space_value)
                pos += 2 if value is None else 1
                continue
        if page in RUN_PAGES and name == "--network":
            # the engine isolates "none" in the R modes and keeps the host
            # stack otherwise; custom networks stay refused
            space_value = value
            if space_value is None and pos + 1 < len(tail) and \
                    not tail[pos + 1].startswith("-"):
                space_value = tail[pos + 1]
            if space_value is not None and \
                    space_value in ALLOWED_VALUES[name]:
                result.append(name + "=" + space_value)
                pos += 2 if value is None else 1
                continue
        if name in ALLOWED_VALUES:
            if value is None and pos + 1 < len(tail) and \
                    not tail[pos + 1].startswith("-"):
                value = tail[pos + 1]
                pos += 1                        # space separated value
            if value is not None and \
                    value.split(",")[0] in ALLOWED_VALUES[name]:
                pos += 1
                continue
            return result, "%s: only %s are available rootless" % (
                name, "/".join(ALLOWED_VALUES[name])), page
        if name in ignored:
            pos += 1
            if value is None and ignored[name] and pos < len(tail):
                pos += 1                        # space separated value
            continue
        reason = _refusal(name, page)
        if reason:
            return result, "%s: %s" % (name, reason), page
        result.append(token)
        pos += 1
    result.extend(tail[pos:])
    return result, None, page


def _refusal(name, page=""):
    """Return a refusal reason for a docker option, or None to keep it."""
    if name in RUN_RESOURCES and page in RESOURCE_PAGES:
        return None
    if name == "--memory-swap" and page in UPDATE_PAGES:
        return None
    for pattern, reason in REFUSED:
        if re.match(pattern, name):
            return reason
    return None


def refusal_reason(name):
    """Public wrapper: the reason an option is refused, or an empty string"""
    return _refusal(name) or ""


def policy(page, long_flag):
    """How one docker option is treated: ignored, refused or supported."""
    if _page_refusal(long_flag, page):
        return "refused"
    if long_flag in ("--security-opt", "--ipc", "--pid", "--uts") and \
            page in RUN_PAGES:
        return "supported"   # applied by the engine, see the run options
    if long_flag in ALLOWED_VALUES or long_flag in _tables(page):
        return "ignored"
    if _refusal(long_flag, page):
        return "refused"
    return "supported"

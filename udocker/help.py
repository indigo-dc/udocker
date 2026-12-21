# -*- coding: utf-8 -*-
"""docker-style help pages.

The layout is docker's: a Usage block, the short description, the command
aliases and an aligned Options list. The content stays udocker's own: the
description, options and notes come from the command docstrings, so a page
never lists a flag the command does not parse.

Usage strings and the command tables are static data; nothing here reads
files from the checkout.
"""

import os
import re
import textwrap

SECTIONS = (
    ("Common Commands",
     ("run", "exec", "ps", "build", "pull", "push", "images", "login",
      "logout", "search", "version", "info")),
    ("Management Commands",
     ("container", "image", "manifest", "network", "system", "volume")),
    ("Commands",
     ("attach", "commit", "cp", "create", "diff", "events", "export",
      "history", "import", "inspect", "kill", "load", "logs", "pause",
      "port", "rename", "restart", "rm", "rmi", "save", "start", "stats",
      "stop", "tag", "top", "unpause", "update", "wait")),
    ("udocker Commands",
     ("clone", "completion", "compose", "install", "mkrepo", "name",
      "protect", "prune", "rmname", "setup", "showconf", "unprotect",
      "verify", "help")),
)

DESCRIPTIONS = {
    "run": "Execute a container, pulling the image if needed",
    "exec": "Execute a command inside a running container",
    "ps": "List containers",
    "build": "Build a container image from a Dockerfile",
    "pull": "Download images from a registry",
    "push": "Upload an image to a registry",
    "images": "List container images",
    "login": "Authenticate into a registry",
    "logout": "Log out from a registry",
    "search": "Search a registry for images",
    "version": "Print docker-like client and server versions",
    "info": "Print docker-like client, engine and host information",
    "container": "Manage containers",
    "image": "Manage images",
    "manifest": "Manage image manifests and manifest lists",
    "network": "Manage networks (rootless: host and none only)",
    "system": "Manage udocker data",
    "volume": "Manage named volumes",
    "attach": "Attach to the stdio of a running container",
    "commit": "Create a new image from a container",
    "cp": "Copy files between the host and a container",
    "create": "Extract image layers and create a container",
    "diff": "Inspect changes to a container filesystem",
    "events": "Stream container events from the repository state",
    "export": "Export a container filesystem to a tar file or stdout",
    "history": "Show the layers of an image",
    "import": "Import an image from a tar file or stdin",
    "inspect": "Print docker-like metadata JSON of containers or images",
    "kill": "Send a signal to a running container",
    "load": "Load an image saved by docker save",
    "logs": "Print the log of a container started with -d",
    "pause": "Pause all processes of a running container",
    "port": "List the published ports of a container",
    "rename": "Rename a container",
    "restart": "Stop and start a container",
    "rm": "Delete one or more containers",
    "rmi": "Delete an image from the local repository",
    "save": "Save an image to a file",
    "start": "Start a container created with run -d",
    "stats": "Display a resource usage snapshot of containers",
    "stop": "Stop a running container",
    "tag": "Create a new tag for an image",
    "top": "Display the running processes of a container",
    "unpause": "Resume a paused container",
    "update": "Update the configuration of containers",
    "wait": "Wait for a container to stop and print its exit code",
    "clone": "Create a duplicate copy of an existing container",
    "completion": "Print a shell completion script",
    "compose": "Run a multi-container project",
    "install": "Download and install the udocker tools and libraries",
    "mkrepo": "Create a local repository in a specified directory",
    "name": "Give a name alias to a container",
    "protect": "Protect a container or image against deletion",
    "prune": "Remove stopped containers and unused images",
    "rmname": "Remove a name alias from a container",
    "setup": "Change container execution settings",
    "showconf": "Print all configuration options",
    "unprotect": "Remove delete protection",
    "verify": "Verify an image",
    "help": "Print help information",
    "container prune": "Remove all stopped containers",
}

DISPLAY = {"container-prune": "container prune"}

USAGE = {
    "attach": "[OPTIONS] CONTAINER",
    "build": "[OPTIONS] PATH | URL | -",
    "clone": "<source-container-id>",
    "commit": "[OPTIONS] CONTAINER [REPOSITORY[:TAG]]",
    "completion": "bash|zsh|fish",
    "compose": "[OPTIONS] COMMAND",
    "container-prune": "[OPTIONS]",
    "cp": "[OPTIONS] CONTAINER:SRC_PATH DEST_PATH|-",
    "create": "[OPTIONS] IMAGE [COMMAND] [ARG...]",
    "diff": "CONTAINER",
    "events": "[OPTIONS]",
    "exec": "[OPTIONS] CONTAINER COMMAND [ARG...]",
    "export": "[OPTIONS] CONTAINER",
    "help": "[COMMAND]",
    "history": "[OPTIONS] IMAGE",
    "images": "[OPTIONS] [REPOSITORY[:TAG]]",
    "import": "[OPTIONS] file|URL|- [REPOSITORY[:TAG]]",
    "info": "[OPTIONS]",
    "inspect": "[OPTIONS] NAME|ID [NAME|ID...]",
    "install": "[OPTIONS]",
    "kill": "[OPTIONS] CONTAINER [CONTAINER...]",
    "load": "[OPTIONS]",
    "login": "[OPTIONS] [SERVER]",
    "logout": "[SERVER]",
    "logs": "[OPTIONS] CONTAINER",
    "mkrepo": "<directory>",
    "name": "<container-id> <container-name>",
    "pause": "CONTAINER [CONTAINER...]",
    "port": "CONTAINER [PRIVATE_PORT[/PROTO]]",
    "protect": "<container-id or repo/image:tag>",
    "prune": "[OPTIONS]",
    "ps": "[OPTIONS]",
    "pull": "[OPTIONS] NAME[:TAG|@DIGEST]",
    "push": "[OPTIONS] NAME[:TAG]",
    "rename": "CONTAINER NEW_NAME",
    "restart": "[OPTIONS] CONTAINER [CONTAINER...]",
    "rm": "[OPTIONS] CONTAINER [CONTAINER...]",
    "rmi": "[OPTIONS] IMAGE [IMAGE...]",
    "rmname": "<container-name>",
    "run": "[OPTIONS] IMAGE [COMMAND] [ARG...]",
    "save": "[OPTIONS] IMAGE [IMAGE...]",
    "search": "[OPTIONS] TERM",
    "setup": "[OPTIONS] <container-id> <mode>",
    "showconf": "",
    "start": "[OPTIONS] CONTAINER [CONTAINER...]",
    "stats": "[OPTIONS] [CONTAINER...]",
    "stop": "[OPTIONS] CONTAINER [CONTAINER...]",
    "tag": "SOURCE_IMAGE[:TAG] TARGET_IMAGE[:TAG]",
    "top": "CONTAINER [ps OPTIONS]",
    "unpause": "CONTAINER [CONTAINER...]",
    "unprotect": "<container-id or repo/image:tag>",
    "update": "[OPTIONS] CONTAINER [CONTAINER...]",
    "verify": "<repo/image:tag>",
    "version": "[OPTIONS]",
    "wait": "CONTAINER [CONTAINER...]",
}

GROUPS = {
    "container": ("Manage containers", (
        ("attach", "Attach to the stdio of a running container"),
        ("commit", "Create a new image from a container"),
        ("cp", "Copy files between the host and a container"),
        ("create", "Extract image layers and create a container"),
        ("diff", "Inspect changes to a container filesystem"),
        ("exec", "Execute a command inside a running container"),
        ("export", "Export a container filesystem to a tar file or stdout"),
        ("inspect", "Print metadata JSON of containers or images"),
        ("kill", "Send a signal to a running container"),
        ("logs", "Print the log of a container started with -d"),
        ("ls", "List containers"),
        ("pause", "Pause all processes of a running container"),
        ("port", "List the published ports of a container"),
        ("prune", "Remove all stopped containers"),
        ("rename", "Rename a container"),
        ("restart", "Stop and start a container"),
        ("rm", "Delete one or more containers"),
        ("run", "Execute a container, pulling the image if needed"),
        ("start", "Start a container created with run -d"),
        ("stats", "Display a resource usage snapshot of containers"),
        ("stop", "Stop a running container"),
        ("top", "Display the running processes of a container"),
        ("unpause", "Resume a paused container"),
        ("update", "Update the configuration of containers"),
        ("wait", "Wait for a container to stop and print its exit code"),
    )),
    "image": ("Manage images", (
        ("build", "Build a container image from a Dockerfile"),
        ("history", "Show the layers of an image"),
        ("import", "Import an image from a tar file or stdin"),
        ("inspect", "Print metadata JSON of containers or images"),
        ("load", "Load an image saved by docker save"),
        ("ls", "List container images"),
        ("prune", "Remove images not used by containers"),
        ("pull", "Download images from a registry"),
        ("push", "Upload an image to a registry"),
        ("rm", "Delete an image from the local repository"),
        ("save", "Save an image to a file"),
        ("tag", "Create a new tag for an image"),
    )),
    "manifest": ("Manage image manifests and manifest lists", (
        ("annotate", "Add architecture and OS data to a manifest list"),
        ("create", "Create a local manifest list"),
        ("inspect", "Display an image manifest or manifest list"),
        ("push", "Push a manifest list to a registry"),
        ("rm", "Delete a manifest list from local storage"),
    )),
    "network": ("Manage networks (rootless: host and none only)", (
        ("connect", "Connect a container to a network (needs root)"),
        ("create", "Create a network (needs root)"),
        ("disconnect", "Disconnect a container (needs root)"),
        ("inspect", "Print network metadata"),
        ("ls", "List the available networks"),
        ("prune", "Remove unused networks"),
        ("rm", "Remove one or more networks (needs root)"),
    )),
    "system": ("Manage udocker data", (
        ("df", "Show disk usage"),
        ("events", "Stream container events from the repository state"),
        ("info", "Print docker-like client, engine and host information"),
        ("prune", "Remove stopped containers and unused images"),
    )),
    "volume": ("Manage named volumes", (
        ("create", "Create a volume"),
        ("inspect", "Display volume metadata"),
        ("ls", "List volumes"),
        ("prune", "Remove volumes not used by containers"),
        ("rm", "Remove one or more volumes"),
    )),
}

GLOBAL_OPTIONS = (
    ("-D", "--debug", "", "Enable debug mode"),
    ("-q", "--quiet", "", "Less verbosity"),
    ("", "--insecure", "", "Allow insecure non authenticated https"),
    ("", "--repo", "string", "Use the repository at this directory"),
    ("", "--config", "string", "Use this configuration file"),
    ("-v", "--version", "", "Print version information and quit"),
    ("-h", "--help", "", "Print help information and quit"),
)

HELP_URL = "https://github.com/sulinivan/udocker"
NAME_PADDING = 11
OPTION_GAP = 3


def _sentence(text):
    """Capitalize the first letter, leave the rest of the text alone"""
    text = text.strip()
    if text and text[0].islower():
        return text[0].upper() + text[1:]
    return text


def _indent_of(line):
    return len(line) - len(line.lstrip())


def _dedent(text):
    """Remove the source indentation of a docstring"""
    lines = text.strip("\n").splitlines()
    widths = [_indent_of(line) for line in lines if line.strip()]
    width = min(widths) if widths else 0
    return [line[width:].rstrip() if line.strip() else "" for line in lines]


def _usage_like(text, title):
    """True for a bare syntax line that the Usage block already covers"""
    tokens = text.split()
    if not tokens or tokens[0].rstrip(":") not in title:
        return False
    if len(tokens) > 6:
        return False
    if not ("<" in text or "[" in text or "|" in text):
        return False
    return not text.endswith((".", ":", ",", ")", ";"))


def _split_flag_line(text):
    """Split a docstring option line into (left, description)"""
    if not text.startswith("-"):
        return None
    match = re.match(r"^(.*?)\s+:\s*(.*)$", text)
    if match and match.group(2).strip():
        return (match.group(1).strip(), match.group(2).strip())
    (left, separator, right) = text.rpartition(":")
    if separator and right.strip() and re.search(r"--[\w-]+", left):
        return (left.strip(), right.strip())
    return None


def _flag_name(left):
    """The flag part of an option token, without the value form"""
    left = left.strip()
    match = re.search(r"--[\w-]+", left)
    if match:
        return match.group(0)
    match = re.search(r"^-[A-Za-z]", left)
    return match.group(0) if match else left


def _parse(docstring, name):
    """Description, options and notes of one command docstring"""
    description = DESCRIPTIONS.get(name, "")
    options = []
    seen = {}
    notes = []
    continued = -1
    lines = _dedent(docstring or "")
    title = set([name, name.replace("-", " ")])
    if name.split():
        title.add(name.split()[0])
    for index, line in enumerate(lines):
        text = line.strip()
        if not text:
            if notes and notes[-1] != "":
                notes.append("")
            continued = -1
            continue
        if index == 0:
            if not description:
                description = _sentence(text.split(":", 1)[1] if ":" in text
                                        else text)
            continue
        split = _split_flag_line(text)
        if split:
            (left, right) = split
            flag = _flag_name(left)
            if flag in seen:
                row = options[seen[flag]]
                if _sentence(right).lower() not in row[1].lower():
                    row[1] += "; " + _sentence(right)
                continued = -1
                continue
            seen[flag] = len(options)
            options.append([left, _sentence(right)])
            continued = len(options) - 1
            continue
        if continued >= 0 and _indent_of(line) >= 8:
            options[continued][1] = options[continued][1] + " " + text
            continue
        continued = -1
        if _usage_like(text, title):
            continue
        notes.append(line)
    while notes and notes[0] == "":
        notes.pop(0)
    while notes and notes[-1] == "":
        notes.pop()
    return description, options, notes


def option_kinds(docstring):
    """(value taking, boolean) option spellings documented in a docstring"""
    (unused, options, unused_notes) = _parse(docstring, "")
    values, booleans = set(), set()
    for (left, unused_description) in options:
        names = []
        takes_value = False
        for part in left.split(","):
            words = part.split()
            if not words:
                continue
            flag = words[0].split("=", 1)[0]
            if not flag.startswith("-"):
                continue
            names.append(flag)
            if "=" in part or len(words) > 1:
                takes_value = True
        if takes_value:
            values.update(names)
        else:
            booleans.update(names)
    return (values, booleans)


def _option_left(left):
    """Align a docstring option token the way docker aligns its flags"""
    if re.match(r"^-\w, ", left):
        return "  " + left
    if left.startswith("--"):
        return "      " + left
    return "  " + left


def _text_width():
    """Width used to wrap the option text, docker's 80 when not a terminal"""
    try:
        return int(os.environ.get("COLUMNS", "")) or 80
    except ValueError:
        return 80


def _option_block(rows):
    """Options: block from (left, description) pairs, docker aligned"""
    rows = sorted(rows, key=lambda row: _flag_name(row[0]))
    lefts = [_option_left(left) for (left, unused) in rows]
    width = max(len(one) for one in lefts) if lefts else 0
    lines = ["Options:"]
    for (left, description) in zip(lefts, [one for (unused, one) in rows]):
        head = left.ljust(width) + " " * OPTION_GAP
        parts = textwrap.wrap(description,
                              width=max(30, _text_width() - len(head)))
        lines.append(head + (parts[0] if parts else ""))
        for part in parts[1:]:
            lines.append(" " * len(head) + part)
    return lines


def _global_block():
    """Global Options: block in docker layout"""
    lefts = []
    for (short, long_name, metavar, unused) in GLOBAL_OPTIONS:
        left = "  " + (short + ", " if short else "    ") + long_name
        if metavar:
            left += " " + metavar
        lefts.append(left)
    width = max(len(one) for one in lefts)
    lines = ["Global Options:"]
    for (left, row) in zip(lefts, GLOBAL_OPTIONS):
        lines.append(left.ljust(width) + " " * OPTION_GAP + row[3])
    return lines


def _command_list(entries, title="Commands"):
    """Commands: block from (name, description) pairs"""
    width = max(NAME_PADDING, max(len(name) for (name, unused) in entries))
    lines = [title + ":"]
    for (name, description) in entries:
        lines.append("  " + name.ljust(width) + " " + description)
    return lines


def top(program):
    """docker-style top level help page"""
    lines = ["Usage:  %s [OPTIONS] COMMAND" % program, "",
             "A self-sufficient runtime for containers", ""]
    for (title, names) in SECTIONS:
        entries = [(DISPLAY.get(name, name), DESCRIPTIONS[name])
                   for name in names]
        lines.extend(_command_list(entries, title))
        lines.append("")
    lines.extend(_global_block())
    lines.append("")
    lines.append("Run '%s COMMAND --help' for more information on a command."
                 % program)
    lines.append("")
    lines.append("For more help on how to use %s, head to %s"
                 % (program, HELP_URL))
    return "\n".join(lines)


def group(program, name):
    """docker-style help page of a command group"""
    (description, entries) = GROUPS[name]
    lines = ["Usage:  %s %s COMMAND" % (program, name), "",
             description, ""]
    lines.extend(_command_list(entries))
    lines.append("")
    lines.append("Run '%s %s COMMAND --help' for more information on a "
                 "command." % (program, name))
    return "\n".join(lines)


def command(program, name, docstring, aliases=()):
    """docker-style help page of one command"""
    display = DISPLAY.get(name, name)
    (description, options, notes) = _parse(docstring, display)
    tail = USAGE.get(name, "")
    usage = "Usage:  %s %s" % (program, display)
    if tail:
        usage += " " + tail
    lines = [usage, "", description or DESCRIPTIONS.get(name, ""), ""]
    alias_list = list(aliases)
    if alias_list:
        alias_list.append(display)
        lines.append("Aliases:")
        lines.append("  " + ", ".join(program + " " + alias
                                      for alias in alias_list))
        lines.append("")
    if options:
        lines.extend(_option_block(options))
        lines.append("")
    if notes:
        lines.extend(notes)
        lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)

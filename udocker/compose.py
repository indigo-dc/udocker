# -*- coding: utf-8 -*-
"""Minimal docker compose support for udocker.

Only the subset that rootless udocker can actually serve is implemented:
services are started detached through the supervisor (any execution mode:
P/F/S use the monitor process group, R uses runc), depends_on orders the
startup, containers are named <project>_<service>_<replica> (one per
replica, from deploy.replicas or --scale) and ports are published by the
userspace TCP forwarder. There is no container network beyond the shared
host network stack and no health checks or restart policies.

The command line after the "compose" word is parsed here on purpose:
CmdParser stops looking for options at the first positional argument, so
compose reads the raw sys.argv and marks every parsed option as used.
"""

import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict

from udocker.config import Config
from udocker.msg import Msg
from udocker.selfexec import child_argv
from udocker.utils.gotemplate import render as render_template
from udocker.utils.portforward import expand_port_spec
from udocker.utils.portforward import parse_port_spec
from udocker.utils.uvolume import Uvolume
from udocker.utils.gotemplate import render_table

# same search order as docker compose v2, no udocker specific names
COMPOSE_FILES = ("compose.yaml", "compose.yml",
                 "docker-compose.yml", "docker-compose.yaml")

# labels docker compose records on every container it creates
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
NUMBER_LABEL = "com.docker.compose.container-number"

SUPPORTED_KEYS = ("image", "build", "container_name", "command",
                  "entrypoint", "environment", "env_file", "ports",
                  "volumes", "working_dir", "user", "labels", "depends_on",
                  "hostname", "extra_hosts", "ulimits", "networks",
                  "network_mode", "stop_signal", "stop_grace_period",
                  "restart", "healthcheck", "ipc", "pid", "runtime",
                  "tmpfs", "shm_size", "mem_limit", "pids_limit",
                  "cpus", "cpu_shares",
                  "cpu_period", "cpu_quota", "read_only", "cap_drop",
                  "security_opt", "deploy", "profiles", "develop", "uts")

ENV_PATTERN = re.compile(
    r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:(?P<op>:-|-|:\?|\?|:\+|\+)(?P<arg>(?:[^{}]|\{[^{}]*\})*))?\}"
    r"|\$(?P<plain>[A-Za-z_][A-Za-z0-9_]*)")

_ACTIVE = []
_ACTIVE_LOCK = threading.Lock()


class ComposeError(Exception):
    """A compose usage or file error"""


class YamlError(ComposeError):
    """A YAML syntax error carrying the file and line number"""


def _warn(text):
    """Report a warning on stderr, so that JSON output stays parseable"""
    Msg().err("Warning: %s" % text, l=Msg.WAR)


RESET = "\033[0m"

_PROGRESS_COLORS = {
    "done": "\033[32m",
    "warning": "\033[1;33m",
    "error": "\033[1;31m",
    "count": "\033[33m",
    "timer": "\033[34m",
}


def _cells(text, width):
    """Clip a string to width terminal cells, marking the cut with dots"""
    # ponytail: len counts characters, not terminal cells; progress rows only
    # carry container and image names, add a wcwidth pass if wide text appears
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[:width - 3] + "..."


def _terminal_size(stream):
    """Width and height of the terminal of stream, 80x24 when unknown"""
    try:
        size = os.get_terminal_size(stream.fileno())
        if size.columns > 0 and size.lines > 0:
            return (size.columns, size.lines)
    except (AttributeError, OSError, ValueError):
        pass
    try:
        (columns, lines) = (int(os.environ.get("COLUMNS") or 80),
                            int(os.environ.get("LINES") or 24))
    except ValueError:
        (columns, lines) = (80, 24)
    return (max(columns, 1), max(lines, 1))


class Progress(object):
    """The docker compose progress writer, the cmd/display package

    One row per resource, keyed by its id ("Container <name>", "Image <ref>",
    "Volume <name>", "Network <name>"). tty keeps the rows and repaints the
    block in place ([+] <operation> done/total plus one line per resource),
    plain and json print one line per event and quiet prints nothing. The
    status of an event is working, done, warning or error and follows the
    per-resource progression docker documents (Creating -> Created, ...).
    """

    SPINNER = ("\u280b", "\u2819", "\u2839", "\u2838", "\u283c", "\u2834",
               "\u2826", "\u2827", "\u2807", "\u280f")

    def __init__(self, mode="plain", detached=False, out=None, now=None):
        self.mode = mode
        self.detached = detached
        self.out = out or sys.stderr
        self.now = now or time.monotonic
        self.operation = ""
        self.rows = OrderedDict()
        self.prev = []
        self.prev_width = 0
        self.color = mode == "tty"

    def start(self, operation):
        """Open the progress block of an operation"""
        self.operation = operation

    def event(self, resource, text, status="working", details="", parent=""):
        """Report one resource event

        With parent set the resource is a layer of the parent row: plain and
        json print it (json adds parent_id), tty aggregates it into the
        parent row and so keeps no row of its own (and no byte counters to
        show either).
        """
        if self.mode == "quiet":
            return
        if self.mode == "json":
            self._json(resource, text, status, details, parent)
            return
        if self.mode == "plain":
            self.out.write(" %s %s %s\n" % (resource, text, details))
            self.out.flush()
            return
        if parent:
            return
        # attached up streams container logs on this terminal: painting the
        # start rows here would repaint over the first log lines (compose does
        # the same, only an explicit start operation shows them)
        if self.operation != "start" and not self.detached and \
                text in ("Starting", "Started"):
            return
        row = self.rows.get(resource)
        if row is None:
            row = {"started": self.now(), "ended": None, "status": status,
                   "text": text, "details": details}
            self.rows[resource] = row
        row["status"] = status
        row["text"] = text
        row["details"] = details
        if status != "working":
            if row["ended"] is None:
                row["ended"] = self.now()
        self._paint()

    def done(self, success=True):
        """Close the block: the painted rows stay on screen"""
        if self.mode == "tty" and self.rows:
            self._paint()
            self.prev = []
            self.prev_width = 0
        self.operation = ""
        self.rows = OrderedDict()

    def _json(self, resource, text, status, details, parent=""):
        """One machine readable event line"""
        message = {"id": resource, "status": _status_text(status),
                   "text": text}
        if parent:
            message["parent_id"] = parent
        if details:
            message["details"] = details
        self.out.write(json.dumps(message, separators=(",", ":")) + "\n")
        self.out.flush()

    def _elapsed(self, row):
        """Seconds spent on the resource, fixed once it completed"""
        ended = row["ended"] if row["ended"] is not None else self.now()
        return max(ended - row["started"], 0)

    def _timer(self, row):
        """The right column of a row: elapsed seconds, one decimal"""
        return "%.1fs" % self._elapsed(row)

    def _color(self, text, kind):
        """Wrap text in the ANSI colour of kind (tty mode only)"""
        if not self.color or not text or kind not in _PROGRESS_COLORS:
            return text
        return _PROGRESS_COLORS[kind] + text + RESET

    def _spin(self, row):
        """The leading glyph: a spinner while working, a mark when finished"""
        status = row["status"]
        if status == "done":
            return self._color("\u2714", "done")
        if status == "warning":
            return self._color("!", "warning")
        if status == "error":
            return self._color("\u2718", "error")
        frame = int(self._elapsed(row) / 0.1) % len(self.SPINNER)
        return self._color(self.SPINNER[frame], "count")

    def _row(self, resource, row, left, timer_width, timer, width):
        """One laid out row: margin, id cell, status, details, right timer"""
        parts = [" ", self._spin(row), " "]
        used = 3
        text = _cells(resource, max(left, 7))
        parts.append(text)
        used += len(text)
        if used < left + 3:
            parts.append(" " * (left + 3 - used))
            used = left + 3
        budget = width - used - timer_width - 2
        if budget > 0:
            text = _cells(row["text"], budget)
            parts.append(" " + self._color(text, row["status"]))
            used += 1 + len(text)
        budget = width - used - timer_width - 2
        if row["details"] and budget >= 5:
            text = _cells(row["details"], budget - 1)
            parts.append(" " + text)
            used += 1 + len(text)
        if width - used - timer_width > 0:
            parts.append(" " * (width - used - timer_width))
            used = width - timer_width
        parts.append(" " * max(timer_width - len(timer), 0))
        parts.append(self._color(timer, "timer"))
        return "".join(parts)

    def _frame(self, width, height):
        """The lines of one repaint, every line within the terminal width"""
        finished = sum(1 for row in self.rows.values()
                       if row["status"] != "working")
        lines = [_cells("[+] %s %d/%d" % (self.operation, finished,
                                          len(self.rows)), width)]
        rows = list(self.rows.items())
        more = 0
        max_rows = max(height - 2, 1)
        if len(rows) > max_rows:
            more = len(rows) - (max_rows - 1)
            rows = rows[:max_rows - 1]
        timers = [self._timer(row) for (dummy, row) in rows]
        timer_width = max([len(timer) for timer in timers] or [0])
        left_max = max([len(resource) for (resource, row) in rows] or [0])
        status_width = max([len(row["text"]) for (dummy, row) in rows] or [0])
        reserve = min(status_width, 20) + 2
        left = min(left_max, max(width - 3 - reserve - timer_width, 10))
        for (index, (resource, row)) in enumerate(rows):
            lines.append(self._row(resource, row, left, timer_width,
                                   timers[index], width))
        if more:
            lines.append(_cells(" ... %d more" % more, width))
        if len(lines) > height:
            lines = lines[:height]
        return lines

    def _paint(self):
        """Repaint the block in place, writing only the rows that changed"""
        if not self.rows or not self.operation:
            return
        (width, height) = _terminal_size(self.out)
        lines = self._frame(width, height)
        if width < self.prev_width:
            # the terminal shrank: the old block may have reflowed, so leave
            # it behind and paint a fresh one below
            self.prev = []
            self.prev_width = 0
        redraw = width != self.prev_width
        if not redraw and lines == self.prev:
            return
        parts = ["\033[?25l"]
        if self.prev:
            parts.append("\033[%dA" % len(self.prev))
        parts.append("\033[1G")
        for (index, line) in enumerate(lines):
            if not redraw and index < len(self.prev) and \
                    self.prev[index] == line:
                parts.append("\n")
                continue
            parts.append("\033[2K" + line + "\n")
        extra = len(self.prev) - len(lines)
        if extra > 0:
            parts.append("\033[2K\n" * extra)
            parts.append("\033[%dA" % extra)
        parts.append("\033[?25h")
        self.out.write("".join(parts))
        self.out.flush()
        self.prev = lines
        self.prev_width = width


def _status_text(status):
    """The status name of the docker event contract"""
    return {"working": "Working", "done": "Done", "warning": "Warning",
            "error": "Error"}.get(status, "Error")


def _progress(options, detached=False):
    """The progress writer selected by --progress and --ansi"""
    requested = _option_text(options, "--progress") or "auto"
    ansi = _option_text(options, "--ansi") or "auto"
    if requested == "auto":
        if ansi == "never" or not sys.stderr.isatty():
            return Progress("plain", detached)
        return Progress("tty", detached)
    if requested == "tty":
        if ansi == "never":
            raise ComposeError("can't use --progress tty while ANSI support"
                               " is disabled")
        return Progress("tty", detached)
    if requested == "plain":
        if ansi == "always":
            raise ComposeError("can't use --progress plain while ANSI support"
                               " is forced")
        return Progress("plain", detached)
    if requested in ("quiet", "none"):
        return Progress("quiet", detached)
    if requested == "json":
        return Progress("json", detached)
    raise ComposeError('unsupported --progress value "%s"' % requested)


def _ansi_enabled(options):
    """True when log prefixes may use ANSI colours (--ansi, --no-color)"""
    if options.get("--no-color"):
        return False
    ansi = _option_text(options, "--ansi", "auto")
    if ansi == "never":
        return False
    if ansi == "always":
        return True
    return sys.stdout.isatty()


class LogPrefixes(object):
    """The "<name> padded | " prefix docker compose puts on every log line

    The width is the longest registered name plus one, colours cycle through
    the compose palette and both grow as containers register, so the lines
    already printed keep their narrower prefix, exactly like docker compose.
    """

    COLORS = ("\033[36m", "\033[33m", "\033[32m", "\033[35m", "\033[34m",
              "\033[1;36m", "\033[1;33m", "\033[1;32m", "\033[1;35m",
              "\033[1;34m")

    def __init__(self, enabled=True, color=True):
        self.enabled = enabled
        self.color = color
        self.index = 0
        self.width = 0
        self.colors = {}
        self.prefixes = {}

    def prefix(self, name):
        """The prefix of one container, registering it on first use"""
        if not self.enabled:
            return ""
        if name not in self.colors:
            self.colors[name] = self.COLORS[self.index % len(self.COLORS)]
            self.index += 1
            self.width = max(self.width, len(name) + 1)
            self.prefixes = dict((item, self._render(item))
                                 for item in self.colors)
        return self.prefixes[name]

    def _render(self, name):
        """The padded and coloured prefix of a registered container"""
        text = name.ljust(self.width) + " | "
        if not self.color:
            return text
        return self.colors[name] + text + RESET


def _strip_comment(line):
    """Cut an inline comment respecting single and double quotes"""
    quote = ""
    escaped = False
    previous = " "
    for (index, char) in enumerate(line):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = ""
                previous = char
                continue
        elif char in ('"', "'"):
            quote = char
        elif char == "#" and previous in (" ", "\t"):
            return line[:index].rstrip()
        previous = char
    return line.rstrip()


def _unquote_key(text):
    """Remove the quotes of a mapping key"""
    if len(text) > 1 and text[0] == text[-1] and text[0] in ('"', "'"):
        return text[1:-1]
    return text


def _split_pair(text):
    """Split 'key: value' at the first top level colon, None if there is
    no such colon. A colon inside quotes or flow collections and a colon
    not followed by a space (8080:80) do not count."""
    depth = 0
    quote = ""
    escaped = False
    for (index, char) in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in ('"', "'"):
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == ":" and depth == 0:
            if index + 1 < len(text) and text[index + 1] not in " \t":
                continue
            key = text[:index].strip()
            if not key:
                return None
            return (_unquote_key(key), text[index + 1:].strip())
    return None


def _split_flow(text):
    """Split the body of a flow collection on top level commas"""
    items = []
    depth = 0
    quote = ""
    escaped = False
    start = 0
    for (index, char) in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in ('"', "'"):
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == "," and depth == 0:
            items.append(text[start:index])
            start = index + 1
    items.append(text[start:])
    return items


def _split_anchor(text):
    """Split '&name rest' into the anchor name and the remaining text"""
    parts = text[1:].split(None, 1)
    name = parts[0] if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    return (name, rest)


def _fold_block(lines):
    """Fold the lines of a > block scalar: single breaks become spaces"""
    result = []
    previous_empty = False
    for line in lines:
        if not line:
            result.append("\n")
            previous_empty = True
            continue
        if result and not previous_empty:
            result.append(" ")
        result.append(line)
        previous_empty = False
    return "".join(result)


class YamlParser(object):
    """Parse the YAML subset used by compose files.

    Supported: block mappings and sequences nested by indentation, plain
    and quoted scalars, comments, empty values, flow sequences [a, b],
    flow mappings {a: b}, block scalars | and > (content kept verbatim,
    blank lines and # included), anchors, aliases and the << merge key.
    Tags and multi document streams are not supported.
    """

    def __init__(self):
        self.filename = "yaml"
        self.anchors = {}
        self._raw = []

    def parse(self, text, filename="yaml"):
        """Parse text and return an OrderedDict"""
        self.filename = filename or "yaml"
        self.anchors = {}
        self._raw = str(text).splitlines()
        lines = self._lines(text)
        if not lines:
            return OrderedDict()
        (value, pos) = self._block(lines, 0, lines[0][0])
        if pos < len(lines):
            raise self._error(lines[pos][2], "unexpected content")
        return value

    def _error(self, lineno, message):
        """Build a YamlError with file and line information"""
        return YamlError("%s:%d: %s" % (self.filename, lineno, message))

    def _lines(self, text):
        """Return (indent, content, lineno) of the lines carrying data"""
        lines = []
        for (index, line) in enumerate(str(text).splitlines()):
            lineno = index + 1
            if line.lstrip(" ").startswith("\t"):
                raise self._error(lineno, "tabs cannot be used for indent")
            content = _strip_comment(line)
            if not content.strip() or content.strip() in ("---", "..."):
                continue
            indent = len(content) - len(content.lstrip(" "))
            lines.append((indent, content.strip(), lineno))
        return lines

    def _block(self, lines, pos, indent):
        """Parse a mapping or a sequence starting at pos"""
        content = lines[pos][1]
        if content == "-" or content.startswith("- "):
            return self._sequence(lines, pos, indent)
        return self._mapping(lines, pos, indent)

    def _mapping(self, lines, pos, indent, first=None):
        """Parse a block mapping; first is an already split leading pair"""
        result = OrderedDict()
        if first is not None:
            pos = self._add_pair(lines, pos, indent, first[0], first[1],
                                 first[2], result)
        while pos < len(lines):
            (current, content, lineno) = lines[pos]
            if current < indent:
                break
            if current > indent:
                raise self._error(lineno, "unexpected indentation")
            if content == "-" or content.startswith("- "):
                break
            pair = _split_pair(content)
            if pair is None:
                raise self._error(lineno, "expected 'key: value'")
            if pair[0] == "<<":
                self._merge(result, self._scalar(pair[1], lineno), lineno)
                pos += 1
                continue
            pos = self._add_pair(lines, pos + 1, indent, pair[0], pair[1],
                                 lineno, result)
        return (result, pos)

    def _sequence(self, lines, pos, indent):
        """Parse a block sequence starting at pos"""
        result = []
        while pos < len(lines):
            (current, content, lineno) = lines[pos]
            if current < indent:
                break
            if current > indent:
                raise self._error(lineno, "unexpected indentation")
            if not (content == "-" or content.startswith("- ")):
                break
            item = content[1:].strip()
            anchor = ""
            if item.startswith("&"):
                (anchor, item) = _split_anchor(item)
            if not item:
                pos += 1
                if pos < len(lines) and lines[pos][0] > indent:
                    (value, pos) = self._block(lines, pos, lines[pos][0])
                else:
                    value = None
                if anchor:
                    self.anchors[anchor] = value
                result.append(value)
                continue
            pair = _split_pair(item)
            if pair is None:
                value = self._scalar(item, lineno)
                pos += 1
            else:
                (value, pos) = self._mapping(
                    lines, pos + 1, indent + 2, (pair[0], pair[1], lineno))
            if anchor:
                self.anchors[anchor] = value
            result.append(value)
        return (result, pos)

    def _add_pair(self, lines, pos, indent, key, rest, lineno, result):
        """Parse the value of one mapping pair, pos is the next line"""
        anchor = ""
        if rest.startswith("&"):
            (anchor, rest) = _split_anchor(rest)
        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            (value, pos) = self._block_scalar(lines, pos, indent, rest,
                                              lineno)
        elif rest:
            value = self._scalar(rest, lineno)
        elif pos < len(lines) and lines[pos][0] > indent:
            (value, pos) = self._block(lines, pos, lines[pos][0])
        elif (pos < len(lines) and lines[pos][0] == indent and
              (lines[pos][1] == "-" or lines[pos][1].startswith("- "))):
            (value, pos) = self._sequence(lines, pos, indent)
        else:
            value = None
        if anchor:
            self.anchors[anchor] = value
        result[key] = value
        return pos

    def _block_scalar(self, lines, pos, indent, style, lineno):
        """Parse a | or > block scalar below the parent indent

        The content comes from the raw lines, so indentation, # and blank
        lines inside the scalar are kept as written.
        """
        start = lineno                       # raw index of the first line
        end = start
        content_indent = None
        while end < len(self._raw):
            raw = self._raw[end]
            stripped = raw.strip()
            current = len(raw) - len(raw.lstrip(" "))
            if stripped and current <= indent:
                break
            if stripped and content_indent is None:
                content_indent = current
            end += 1
        content = []
        for raw in self._raw[start:end]:
            if not raw.strip():
                content.append("")
            elif content_indent is None:
                content.append(raw.strip())
            else:
                content.append(raw[content_indent:])
        while pos < len(lines) and lines[pos][2] - 1 < end:
            pos += 1
        if style.startswith("|"):
            text = "\n".join(content)
        else:
            text = _fold_block(content)
        if style[-1] == "-":
            return (text.rstrip("\n"), pos)
        if style[-1] == "+":
            return (text + "\n" if text else "", pos)
        return (text.rstrip("\n") + "\n" if text else "", pos)

    def _merge(self, result, value, lineno):
        """YAML merge key: add the entries of the sources not set yet"""
        sources = value if isinstance(value, list) else [value]
        for source in sources:
            if not isinstance(source, dict):
                raise self._error(lineno, "merge value must be a mapping")
            for (key, item) in source.items():
                if key not in result:
                    result[key] = item

    def _scalar(self, text, lineno):
        """Parse a scalar or a flow collection"""
        text = text.strip()
        if not text:
            return None
        if text.startswith("*"):
            name = text[1:].strip()
            if name not in self.anchors:
                raise self._error(lineno, "unknown anchor: %s" % name)
            return self.anchors[name]
        if text.startswith("&"):
            (name, rest) = _split_anchor(text)
            value = self._scalar(rest, lineno) if rest else None
            self.anchors[name] = value
            return value
        if text[0] in ('"', "'"):
            return self._unquote(text, lineno)
        if text[0] == "[":
            return self._flow_sequence(text, lineno)
        if text[0] == "{":
            return self._flow_mapping(text, lineno)
        if text.lower() in ("null", "~"):
            return None
        if text.lower() in ("true", "false"):
            return text.lower() == "true"
        if re.match(r"^[+-]?[0-9]+$", text):
            return int(text)
        if re.match(r"^[+-]?[0-9]+\.[0-9]+$", text):
            return float(text)
        return text

    def _unquote(self, text, lineno):
        """Remove the quotes of a quoted scalar"""
        quote = text[0]
        if len(text) < 2 or text[-1] != quote:
            raise self._error(lineno, "unterminated quoted string")
        if quote == "'":
            return text[1:-1].replace("''", "'")
        try:
            return json.loads(text)
        except ValueError:
            raise self._error(lineno, "invalid quoted string")

    def _flow_sequence(self, text, lineno):
        """Parse a [a, b] flow sequence"""
        if not text.endswith("]"):
            raise self._error(lineno, "unterminated flow sequence")
        result = []
        for item in _split_flow(text[1:-1]):
            if item.strip():
                result.append(self._scalar(item, lineno))
        return result

    def _flow_mapping(self, text, lineno):
        """Parse a {a: b} flow mapping"""
        if not text.endswith("}"):
            raise self._error(lineno, "unterminated flow mapping")
        result = OrderedDict()
        for item in _split_flow(text[1:-1]):
            item = item.strip()
            if not item:
                continue
            pair = _split_pair(item)
            if pair is None:
                raise self._error(lineno, "expected 'key: value'")
            if pair[1]:
                result[pair[0]] = self._scalar(pair[1], lineno)
            else:
                result[pair[0]] = None
        return result


def expand_env(text):
    """Substitute compose variable references from the environment.

    Supports $VAR, ${VAR}, ${VAR:-default}, ${VAR-default}, ${VAR:+alt},
    ${VAR+alt}, ${VAR:?err} and ${VAR?err}; a missing variable expands to
    an empty string with a warning, a required one raises. $$ is the
    escape for a literal $.
    """
    def replace(match):
        """Replace one variable reference"""
        name = match.group("name") or match.group("plain")
        op = match.group("op")
        argument = expand_env(match.group("arg") or "")
        value = os.environ.get(name)
        if op is None:
            if value is None:
                _warn("environment variable not set: %s" % name)
                return ""
            return value
        if op == ":-":
            return value if value else argument
        if op == "-":
            return value if value is not None else argument
        if op == ":+":
            return argument if value else ""
        if op == "+":
            return argument if value is not None else ""
        if op == ":?":
            if value:
                return value
            raise ComposeError("required variable %s is missing a value:"
                               " %s" % (name, argument))
        if op == "?":
            if value is not None:
                return value
            raise ComposeError("required variable %s is missing a value:"
                               " %s" % (name, argument))
        return value or ""

    marker = "\0"
    protected = str(text).replace("$$", marker)
    return ENV_PATTERN.sub(replace, protected).replace(marker, "$")


def _substitute(value):
    """Recursively expand environment variables in parsed values"""
    if isinstance(value, dict):
        return OrderedDict((key, _substitute(item))
                           for (key, item) in value.items())
    if isinstance(value, list):
        return [_substitute(item) for item in value]
    if isinstance(value, str):
        return expand_env(value)
    return value


def _validate_model(raw, filename):
    """Check the top level of a parsed compose model"""
    services = raw.get("services")
    if not isinstance(services, dict) or not services:
        raise ComposeError("%s: no services defined" % filename)
    volumes = raw.get("volumes")
    if volumes is not None and not isinstance(volumes, dict):
        raise ComposeError("%s: volumes must be a mapping" % filename)
    for key in ("include", "secrets", "configs"):
        if key in raw:
            _warn("%s is not supported and is ignored" % key)
    return raw


APPEND_KEYS = ("ports", "expose", "volumes", "environment", "labels",
               "extra_hosts", "dns", "dns_search", "tmpfs", "cap_add",
               "cap_drop", "devices", "security_opt", "sysctls", "links",
               "ulimits")


def _merge_environment(base, override):
    """Merge environment lists by variable name, the override winning"""
    merged = OrderedDict()
    for item in list(base) + list(override):
        text = str(item)
        (key, separator, dummy) = text.partition("=")
        merged[key if separator else text] = text
    return list(merged.values())


def merge_models(base, override, key=""):
    """Merge two compose models, the override file winning.

    Mappings are merged key by key, scalars are replaced, and the
    sequences that docker appends (ports, volumes, environment, ...) are
    appended with duplicates removed; command and entrypoint keep the
    value of the last file.
    """
    if isinstance(base, dict) and isinstance(override, dict):
        result = OrderedDict(base)
        for (name, value) in override.items():
            if name in result:
                result[name] = merge_models(result[name], value, name)
            else:
                result[name] = value
        return result
    if isinstance(base, list) and isinstance(override, list) and \
            key in APPEND_KEYS:
        if key == "environment":
            return _merge_environment(base, override)
        result = list(base)
        for item in override:
            if item not in result:
                result.append(item)
        return result
    return override


def read_model(path, interpolate=True):
    """Read one compose file into a raw model mapping"""
    try:
        with open(path, "r") as filep:
            text = filep.read()
    except (IOError, OSError) as error:
        raise ComposeError("cannot read %s: %s" % (path, error))
    raw = YamlParser().parse(text, path)
    return _substitute(raw) if interpolate else raw


class ComposeFile(object):
    """A parsed compose file with a validated services section"""

    def __init__(self):
        self.path = ""
        self.raw = OrderedDict()

    def parse(self, text, filename="compose"):
        """Parse compose text and return the raw mapping"""
        raw = _substitute(YamlParser().parse(text, filename))
        _validate_model(raw, filename)
        self.path = filename
        self.raw = raw
        return raw

    def load(self, path):
        """Read and parse a compose file"""
        raw = read_model(path)
        _validate_model(raw, path)
        self.path = path
        self.raw = raw
        return raw

    def services(self):
        """Return the services mapping"""
        return self.raw.get("services") or OrderedDict()

    def volume_defs(self):
        """Top-level named volume declarations"""
        volumes = self.raw.get("volumes")
        if isinstance(volumes, dict):
            return volumes
        return OrderedDict()


def normalize_name(value):
    """Lowercase a name and replace the characters that container and
    image names do not accept with an underscore"""
    return re.sub(r"[^a-z0-9_-]", "_", str(value).lower())


def container_name(project, service):
    """Default container name of a service, as docker compose names it"""
    return "%s_%s_1" % (normalize_name(project), normalize_name(service))


def replica_prefix(project, service):
    """Prefix shared by the generated replica container names of a service"""
    return "%s_%s_" % (normalize_name(project), normalize_name(service))


def oneoff_name(project_name, service):
    """Container name of a one-off `compose run` container"""
    return replica_prefix(project_name, service) + "run_" + \
        os.urandom(4).hex()


def replica_names(project, service, replicas):
    """Container names of the replicas of a service, replica 1 first"""
    prefix = replica_prefix(project, service)
    return [prefix + str(index) for index in range(1, replicas + 1)]


def compose_labels(project, service, number=1):
    """Labels docker compose records on every container of a service"""
    return [
        PROJECT_LABEL + "=" + project,
        SERVICE_LABEL + "=" + service,
        NUMBER_LABEL + "=" + str(number),
        "com.docker.compose.version=" + COMPOSE_VERSION,
    ]


def container_number(project, service, name):
    """Replica number encoded in a generated container name"""
    prefix = replica_prefix(project, service)
    suffix = name[len(prefix):] if str(name).startswith(prefix) else ""
    if suffix.isdigit():
        return int(suffix)
    return 1


def parse_replicas(deploy, service=""):
    """Replica count of the deploy section, 1 when it is not set"""
    if not isinstance(deploy, dict):
        return 1
    value = deploy.get("replicas")
    if value is None:
        return 1
    try:
        count = int(value)
    except (TypeError, ValueError):
        raise ComposeError("service %s: deploy.replicas must be a number: %s"
                           % (service, value))
    if count < 0:
        raise ComposeError("service %s: deploy.replicas cannot be negative: %s"
                           % (service, value))
    return count


def default_image(project, service):
    """Image tag given to a service that only has a build section"""
    return "%s_%s:latest" % (normalize_name(project), normalize_name(service))


def parse_command(value):
    """Normalize a command or entrypoint to a list of arguments"""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    try:
        return shlex.split(str(value))
    except ValueError as error:
        raise ComposeError("cannot parse command %s: %s" % (value, error))


def _dotenv_lines(lines, values):
    """Add the KEY=VALUE lines of one dotenv file to a mapping"""
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("export "):
            text = text[len("export "):]
        (key, separator, value) = text.partition("=")
        if not separator:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key.strip():
            values[key.strip()] = value


def load_dotenv(directory):
    """Read the compose .env file of a directory, empty when missing"""
    values = OrderedDict()
    path = os.path.join(directory, ".env")
    try:
        with open(path, "r") as filep:
            lines = filep.read().splitlines()
    except (IOError, OSError):
        return values
    _dotenv_lines(lines, values)
    return values


def read_env_file(path):
    """Read an --env-file given on the command line"""
    try:
        with open(path, "r") as filep:
            lines = filep.read().splitlines()
    except (IOError, OSError) as error:
        raise ComposeError("cannot read env file %s: %s" % (path, error))
    values = OrderedDict()
    _dotenv_lines(lines, values)
    return values


def parse_env_files(value, compose_dir):
    """Read compose env_file entries into VAR=VALUE items"""
    result = []
    if value is None:
        return result
    files = value if isinstance(value, list) else [value]
    for item in files:
        required = True
        if isinstance(item, dict):
            path = str(item.get("path") or "")
            required = item.get("required", True)
            if not path:
                raise ComposeError("env_file entry requires a path")
        else:
            path = str(item)
        if not os.path.isabs(path):
            path = os.path.normpath(os.path.join(compose_dir, path))
        try:
            with open(path, "r") as filep:
                lines = filep.read().splitlines()
        except (IOError, OSError) as error:
            if not required:
                _warn("optional env_file not found: %s" % path)
                continue
            raise ComposeError("cannot read env_file %s: %s" % (path, error))
        for line in lines:
            entry = line.strip()
            if not entry or entry.startswith("#"):
                continue
            if entry.startswith("export "):
                entry = entry[len("export "):]
            if "=" not in entry:
                _warn("env_file line without value ignored: %s" % entry)
                continue
            (key, dummy, val) = entry.partition("=")
            val = val.strip()
            if (len(val) >= 2 and val[0] == val[-1] and
                    val[0] in ('"', "'")):
                val = val[1:-1]
            result.append("%s=%s" % (key.strip(), val))
    return result


def parse_ulimits(value):
    """Normalize compose ulimits to docker --ulimit statements"""
    result = []
    if value is None:
        return result
    if not isinstance(value, dict):
        raise ComposeError("ulimits must be a mapping")
    for (name, spec) in value.items():
        if isinstance(spec, dict):
            soft = spec.get("soft")
            hard = spec.get("hard", soft)
            if soft is None:
                raise ComposeError("ulimits %s: soft required" % name)
            result.append("%s=%s:%s" % (name, soft, hard))
        else:
            result.append("%s=%s" % (name, spec))
    return result


def parse_tmpfs(value):
    """Normalize compose tmpfs (string or list) to docker --tmpfs specs"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value]
    raise ComposeError("tmpfs must be a string or a list")


def _scalar_text(value):
    """A YAML scalar as docker compose renders it inside a string"""
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def parse_environment(value):
    """Normalize environment to a list of VAR=VALUE items"""
    result = []
    if value is None:
        return result
    if isinstance(value, dict):
        for (key, item) in value.items():
            result.append("%s=%s" % (key, _scalar_text(item)))
        return result
    if isinstance(value, list):
        for item in value:
            item = str(item)
            if "=" in item:
                result.append(item)
            else:
                _warn("environment without value ignored: %s" % item)
        return result
    raise ComposeError("environment must be a mapping or a list")


def _long_port(item):
    """Normalize a long-syntax ports entry to the short form"""
    target = item.get("target")
    if target in (None, ""):
        raise ComposeError("ports entry requires target")
    mode = str(item.get("mode") or "ingress").strip()
    if mode not in ("ingress", "host"):
        raise ComposeError("invalid ports mode: %s" % mode)
    if mode == "host":
        _warn("ports mode host is not supported rootless, using ingress")
    protocol = str(item.get("protocol") or "tcp").strip().lower()
    host_ip = str(item.get("host_ip") or "").strip()
    published = item.get("published")
    spec = str(target)
    if published not in (None, ""):
        spec = "%s:%s" % (str(published), spec)
    if host_ip:
        if ":" in host_ip:
            host_ip = "[%s]" % host_ip
        spec = "%s:%s" % (host_ip, spec)
    if protocol != "tcp":
        spec = "%s/%s" % (spec, protocol)
    return spec


def parse_ports(value):
    """Normalize ports to a list of [address:]host:container tcp pairs.

    Short and long syntax are both accepted and ranges are expanded into
    one pair per published port. udocker publishes ports with a userspace
    TCP forwarder, therefore udp and invalid ranges are reported and
    skipped.
    """
    result = []
    if value is None:
        return result
    if not isinstance(value, list):
        raise ComposeError("ports must be a list")
    for item in value:
        if isinstance(item, dict):
            item = _long_port(item)
        try:
            mappings = expand_port_spec(item)
        except ValueError as error:
            _warn("%s, ignored: %s" % (error, item))
            continue
        if not mappings:
            _warn("invalid port mapping, ignored: %s" % str(item))
            continue
        if mappings[0][3] != "tcp":
            _warn("only tcp ports are supported, ignored: %s" % str(item))
            continue
        for (address, host, container, dummy) in mappings:
            if not host:
                result.append(str(container))
            elif address:
                if ":" in address:
                    address = "[%s]" % address
                result.append("%s:%s:%s" % (address, host, container))
            else:
                result.append("%s:%s" % (host, container))
    return result


def _long_volume(item):
    """Normalize a long-syntax volumes entry to the short form"""
    kind = str(item.get("type") or "volume").strip().lower()
    target = item.get("target")
    if not target:
        raise ComposeError("volumes entry requires target")
    if kind == "tmpfs":
        _warn("long-syntax tmpfs volume ignored, use the tmpfs service key:"
              " %s" % target)
        return None
    if kind not in ("bind", "volume"):
        raise ComposeError("unsupported volume type: %s" % kind)
    source = item.get("source")
    if kind == "bind" and not source:
        raise ComposeError("bind volume requires source")
    bind = item.get("bind")
    if isinstance(bind, dict) and bind.get("propagation"):
        _warn("bind propagation is not supported: %s" % bind["propagation"])
    volume = item.get("volume")
    if isinstance(volume, dict) and volume.get("nocopy"):
        _warn("volume nocopy is ignored")
    spec = "%s:%s" % (source, target) if source else str(target)
    if item.get("read_only"):
        spec += ":ro"
    return spec


def parse_volumes(value, compose_dir, project="", volume_defs=None,
                  resolve_paths=True):
    """Normalize volumes to a list of host:container bind mounts.

    Relative bind paths are resolved against the compose file directory
    unless --no-path-resolution asks for the raw values. A source without a
    path separator is a named volume: it is mapped to an udocker named
    volume, prefixed with the project name like docker compose does, unless
    the top-level declaration sets name: or external: true. The volume
    itself is created by the udocker run child.
    """
    result = []
    if value is None:
        return result
    if not isinstance(value, list):
        raise ComposeError("volumes must be a list")
    for item in value:
        if isinstance(item, dict):
            item = _long_volume(item)
            if item is None:
                continue
        spec = os.path.expanduser(str(item))
        if Uvolume(spec).anonymous:
            result.append(spec)
            continue
        if ":" not in spec:
            _warn("anonymous volume ignored: %s" % spec)
            continue
        (host, container) = spec.split(":", 1)
        if not host or not container:
            raise ComposeError("invalid volume: %s" % spec)
        if not os.path.isabs(host):
            if host.startswith("."):
                if resolve_paths:
                    host = os.path.normpath(os.path.join(compose_dir, host))
            else:
                host = volume_name(project, host, volume_defs)
        result.append("%s:%s" % (host, container))
    return result


def volume_name(project, source, volume_defs=None):
    """Name of the udocker volume serving a compose named volume"""
    if not isinstance(volume_defs, dict):
        volume_defs = {}
    if source not in volume_defs:
        _warn("volume %s is not declared in the top-level volumes,"
              " using %s_%s" % (source, project, source))
    declared = volume_defs.get(source)
    definition = declared if isinstance(declared, dict) else {}
    explicit = definition.get("name")
    if definition.get("external"):
        return str(explicit or source)
    if explicit:
        return str(explicit)
    return "%s_%s" % (project, source)


def parse_duration(value):
    """Compose duration ('10s', '1m30s', bare number) to seconds"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    units = {"h": 3600, "m": 60, "s": 1}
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
    return total


def parse_healthcheck(value):
    """Normalize a compose healthcheck mapping to docker-ish fields"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ComposeError("healthcheck must be a mapping")
    if value.get("disable"):
        return {"test": ["NONE"]}
    test = value.get("test")
    if isinstance(test, list):
        test = [str(item) for item in test]
    elif test is not None:
        test = ["CMD-SHELL", str(test)]
    result = {"test": test}
    for key in ("interval", "timeout", "start_period"):
        result[key] = parse_duration(value.get(key))
    retries = value.get("retries")
    try:
        result["retries"] = int(retries) if retries is not None else None
    except (TypeError, ValueError):
        raise ComposeError("healthcheck retries must be a number")
    return result


def parse_extra_hosts(value):
    """Normalize extra_hosts to a list of host:ip entries"""
    result = []
    if value is None:
        return result
    if isinstance(value, dict):
        return ["%s:%s" % (host, address) for (host, address) in value.items()]
    if isinstance(value, list):
        for item in value:
            text = str(item)
            if "=" in text:
                (host, address) = text.split("=", 1)
                result.append("%s:%s" % (host, address))
            else:
                result.append(text)
        return result
    return [str(value)]


def parse_strings(value):
    """Normalize a compose key that holds a single string or a list"""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def parse_labels(value):
    """Normalize labels to a list of key=value items"""
    result = []
    if value is None:
        return result
    if isinstance(value, dict):
        for (key, item) in value.items():
            result.append("%s=%s" % (key, _scalar_text(item)))
        return result
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def parse_depends_conditions(value):
    """Conditions of a long-syntax depends_on mapping, empty for the list"""
    result = {}
    if isinstance(value, dict):
        for (name, spec) in value.items():
            condition = "service_started"
            if isinstance(spec, dict) and spec.get("condition"):
                condition = str(spec["condition"])
            result[str(name)] = condition
    return result


def parse_depends_on(value):
    """Normalize depends_on, short or long syntax, to service names"""
    if value is None:
        return []
    if isinstance(value, dict):
        return [str(name) for name in value]
    if isinstance(value, list):
        return [str(name) for name in value]
    return [str(value)]


def _service_networks(value):
    """Network names a service joins (a list or a name-to-config mapping)"""
    if value is None:
        return []
    if isinstance(value, dict):
        return sorted(str(key) for key in value)
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [str(value)]


def service_aliases(config):
    """Network aliases a service declares: networks: {net: {aliases: [...]}}"""
    result = []
    networks = config.get("networks") if isinstance(config, dict) else None
    if not isinstance(networks, dict):
        return result
    for definition in networks.values():
        if not isinstance(definition, dict):
            continue
        for alias in definition.get("aliases") or []:
            name = str(alias).strip()
            if name and name not in result:
                result.append(name)
    return result


def _service_netmode(service, config):
    """The --network value of a service, warning when it cannot be honoured

    "none" is isolated in the R execution modes, "host" is the rootless
    default; compose bridge networks and service:/container: modes cannot
    be provided without root and are reported once per service.
    """
    mode = config.get("network_mode")
    text = str(mode).strip() if mode is not None else ""
    if text in ("none", "host"):
        return text
    if text:
        _warn("service %s: network_mode %s is not supported rootless; the"
              " host stack is used" % (service, text))
        return ""
    if _service_networks(config.get("networks")):
        _warn("service %s: compose networks are not isolated rootless; the"
              " host stack is used" % service)
    return ""


def parse_watch(value, compose_dir):
    """The develop.watch rules of one service"""
    if value is None:
        return []
    if not isinstance(value, dict):
        raise ComposeError("service develop must be a mapping")
    rules = value.get("watch") or []
    if not isinstance(rules, (list, tuple)):
        raise ComposeError("develop.watch must be a list")
    parsed = []
    for item in rules:
        if not isinstance(item, dict):
            raise ComposeError("develop.watch entry must be a mapping")
        action = str(item.get("action") or "sync").strip()
        if action not in WATCH_ACTIONS:
            raise ComposeError("invalid watch action: %s (use: %s)"
                               % (action, ", ".join(WATCH_ACTIONS)))
        source = str(item.get("path") or "")
        if not source:
            raise ComposeError("develop.watch requires a path")
        if not os.path.isabs(source):
            source = os.path.join(compose_dir, source)
        target = str(item.get("target") or "")
        if "sync" in action:
            if not target:
                raise ComposeError("watch action %s requires a target"
                                   % action)
            if not target.startswith("/"):
                raise ComposeError("watch target must be absolute: %s"
                                   % target)
        sync = item.get("initial_sync")
        parsed.append({
            "action": action,
            "path": os.path.normpath(source),
            "target": target or "/",
            "ignore": parse_strings(item.get("ignore")),
            "initial_sync": True if sync is None else _flag_value(sync),
        })
    return parsed


def _flag_value(value):
    """A compose flag written as a YAML boolean or as a string"""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "on", "1")
    return bool(value)


def _build_config(value, service):
    """Return the raw build context of a service, or None"""
    if isinstance(value, dict):
        for key in value:
            if key != "context":
                _warn("service %s: unsupported build key ignored: %s"
                      % (service, key))
        return value.get("context") or "."
    if isinstance(value, str) and value:
        return value
    return None


def normalize_service(project, service, config, compose_dir,
                      volume_defs=None, resolve_env=True, resolve_paths=True):
    """Return a normalized description of one service.

    Unknown keys are reported and ignored instead of failing the project,
    so a compose file that uses unsupported features still starts the
    parts that udocker can run. resolve_env and resolve_paths implement the
    --no-env-resolution and --no-path-resolution config options.
    """
    if not isinstance(config, dict):
        raise ComposeError("service %s: expected a mapping" % service)
    for key in config:
        if key not in SUPPORTED_KEYS:
            _warn("service %s: unsupported key ignored: %s" % (service, key))
    context = _build_config(config.get("build"), service)
    if context and resolve_paths and not os.path.isabs(context):
        context = os.path.normpath(os.path.join(compose_dir, context))
    image = config.get("image")
    if image is not None:
        image = str(image)
    if not image:
        if not context:
            raise ComposeError("service %s: image or build required"
                               % service)
        image = default_image(project, service)
    name = config.get("container_name")
    if not name:
        name = container_name(project, service)
    replicas = parse_replicas(config.get("deploy"), service)
    if config.get("container_name") and replicas > 1:
        _warn("service %s: deploy.replicas is ignored with container_name"
              % service)
        replicas = 1
    environment = parse_environment(config.get("environment"))
    env_file_values = []
    if resolve_env:
        env_file_values = parse_env_files(config.get("env_file"), compose_dir)
    merged = OrderedDict()
    for item in env_file_values + environment:
        (key, separator, value) = item.partition("=")
        if separator:
            merged[key] = value
    environment = ["%s=%s" % (key, value) for (key, value) in merged.items()]
    return {
        "image": image,
        "container_name": str(name),
        "replicas": replicas,
        "build": context,
        "command": parse_command(config.get("command")),
        "entrypoint": parse_command(config.get("entrypoint")),
        "environment": environment,
        "ports": parse_ports(config.get("ports")),
        "volumes": parse_volumes(config.get("volumes"), compose_dir,
                                 project, volume_defs, resolve_paths),
        "working_dir": str(config.get("working_dir") or ""),
        "user": str(config.get("user") or ""),
        "labels": parse_labels(config.get("labels")),
        "hostname": str(config.get("hostname") or ""),
        "extra_hosts": parse_extra_hosts(config.get("extra_hosts")),
        "ulimits": parse_ulimits(config.get("ulimits")),
        "tmpfs": parse_tmpfs(config.get("tmpfs")),
        "shm_size": parse_shm_size(config.get("shm_size")),
        "mem_limit": str(config.get("mem_limit") or ""),
        "pids_limit": config.get("pids_limit"),
        "cpus": config.get("cpus"),
        "cpu_shares": config.get("cpu_shares"),
        "read_only": _flag_value(config.get("read_only")),
        "cap_drop": parse_strings(config.get("cap_drop")),
        "security_opt": parse_strings(config.get("security_opt")),
        "ipc": str(config.get("ipc") or ""),
        "pid": str(config.get("pid") or ""),
        "runtime": str(config.get("runtime") or ""),
        "network_mode": str(config.get("network_mode") or ""),
        "netmode": _service_netmode(service, config),
        "uts": str(config.get("uts") or ""),
        "networks": _service_networks(config.get("networks")),
        "cpu_period": config.get("cpu_period"),
        "cpu_quota": config.get("cpu_quota"),
        "stop_signal": str(config.get("stop_signal") or ""),
        "stop_timeout": parse_duration(config.get("stop_grace_period")),
        "restart": str(config.get("restart") or ""),
        "healthcheck": parse_healthcheck(config.get("healthcheck")),
        "depends_on": parse_depends_on(config.get("depends_on")),
        "depends_conditions": parse_depends_conditions(
            config.get("depends_on")),
        "develop": parse_watch(config.get("develop"), compose_dir),
    }


def build_arguments(plan, extra=()):
    """udocker build command line for a service, None if it is not built"""
    if not plan["build"]:
        return None
    return (["build", "-t=" + plan["image"], "--force"] + list(extra) +
            [plan["build"]])


def create_arguments(plan, name=None, labels=None):
    """udocker create command line for a service replica"""
    args = ["create", "--name=" + (name or plan["container_name"])]
    for item in list(plan.get("labels") or []) + list(labels or []):
        args.append("--label=" + item)
    args.append(plan["image"])
    return args


def run_arguments(plan, name=None):
    """udocker run command line of a service replica, detached.

    Every option goes before the container name because CmdParser stops
    reading options at the first positional argument.
    """
    args = ["run", "-d"]
    for item in plan["environment"]:
        args.append("--env=" + item)
    for item in plan["volumes"]:
        args.append("--volume=" + item)
    for item in plan.get("tmpfs") or []:
        args.append("--tmpfs=" + item)
    for item in plan["ports"]:
        args.append("--publish=" + item)
    if plan.get("shm_size"):
        args.append("--shm-size=" + plan["shm_size"])
    if plan["working_dir"]:
        args.append("--workdir=" + plan["working_dir"])
    if plan["user"]:
        args.append("--user=" + plan["user"])
    if plan["entrypoint"]:
        args.append("--entrypoint=" + " ".join(plan["entrypoint"]))
    if plan.get("hostname"):
        args.append("--hostname=" + plan["hostname"])
    for item in plan.get("extra_hosts") or []:
        args.append("--add-host=" + item)
    for item in plan.get("dns_hosts") or []:
        args.append("--add-host=" + item)
    for item in plan["labels"]:
        args.append("--label=" + item)
    for item in plan.get("ulimits") or []:
        args.append("--ulimit=" + item)
    if plan.get("mem_limit"):
        args.append("--memory=" + plan["mem_limit"])
    if plan.get("pids_limit") is not None:
        args.append("--pids-limit=%s" % plan["pids_limit"])
    if plan.get("cpus") is not None:
        args.append("--cpus=%s" % plan["cpus"])
    if plan.get("cpu_shares") is not None:
        args.append("--cpu-shares=%s" % plan["cpu_shares"])
    if plan.get("read_only"):
        args.append("--read-only")
    for item in plan.get("cap_drop") or []:
        args.append("--cap-drop=" + item)
    for item in plan.get("security_opt") or []:
        args.append("--security-opt=" + item)
    if plan.get("uts"):
        args.append("--uts=" + plan["uts"])
    if plan.get("ipc"):
        args.append("--ipc=" + plan["ipc"])
    if plan.get("pid"):
        args.append("--pid=" + plan["pid"])
    if plan.get("runtime"):
        args.append("--runtime=" + plan["runtime"])
    if plan.get("cpu_period") is not None:
        args.append("--cpu-period=%s" % plan["cpu_period"])
    if plan.get("cpu_quota") is not None:
        args.append("--cpu-quota=%s" % plan["cpu_quota"])
    if plan.get("stop_signal"):
        args.append("--stop-signal=" + plan["stop_signal"])
    if plan.get("stop_timeout") is not None:
        args.append("--stop-timeout=" + str(plan["stop_timeout"]))
    if plan.get("restart"):
        args.append("--restart=" + plan["restart"])
    health = plan.get("healthcheck") or {}
    test = health.get("test")
    if test:
        if test[0] == "NONE":
            args.append("--health-cmd=NONE")
        else:
            args.append("--health-cmd=" + " ".join(test[1:]))
    for key, flag in (("interval", "--health-interval="),
                      ("timeout", "--health-timeout="),
                      ("start_period", "--health-start-period=")):
        if health.get(key) is not None:
            args.append(flag + "%gs" % health[key])
    if health.get("retries") is not None:
        args.append("--health-retries=%d" % health["retries"])
    if plan.get("netmode"):
        args.append("--network=" + plan["netmode"])
    args.append(name or plan["container_name"])
    args.extend(plan["command"])
    return args


def topo_sort(services, selected=None):
    """Order services so that dependencies come before their dependants.

    An unknown service or a dependency cycle raises ComposeError. A
    service named in selected pulls in its dependencies as well.
    """
    order = []
    state = {}

    def visit(name):
        """Depth first visit of one service"""
        if name not in services:
            raise ComposeError("unknown service: %s" % name)
        if not isinstance(services[name], dict):
            raise ComposeError("service %s: expected a mapping" % name)
        if state.get(name) == "done":
            return
        if state.get(name) == "visiting":
            raise ComposeError("dependency cycle at service: %s" % name)
        state[name] = "visiting"
        for dependency in parse_depends_on(services[name].get("depends_on")):
            visit(dependency)
        state[name] = "done"
        order.append(name)

    for name in (selected or list(services)):
        visit(name)
    return order


class ComposeProject(object):
    """A compose file, its project name and the service plans"""

    def __init__(self, path, name=None, directory=None, env_files=(),
                 profiles=(), interpolate=True, resolve_env=True,
                 resolve_paths=True):
        files = list(path) if isinstance(path, (list, tuple)) else [path]
        if not files:
            raise ComposeError("no compose file selected")
        self.path = files[0]
        self.files = files
        self.dir = directory or os.path.dirname(os.path.abspath(files[0]))
        self.resolve_env = resolve_env
        self.resolve_paths = resolve_paths
        self.interpolate = interpolate
        self.enabled_profiles = list(profiles)
        dotenv = load_dotenv(self.dir)
        for env_path in env_files:
            dotenv.update(read_env_file(env_path))
        restore = []
        for (key, value) in dotenv.items():
            if key not in os.environ:
                restore.append(key)
                os.environ[key] = value
        try:
            models = [read_model(item, interpolate) for item in files]
        finally:
            for key in restore:
                os.environ.pop(key, None)
        raw = models[0]
        for override in models[1:]:
            raw = merge_models(raw, override)
        _validate_model(raw, files[0])
        self.file = ComposeFile()
        self.file.path = self.path
        self.file.raw = raw
        self.services = self._enabled_services(raw.get("services") or
                                               OrderedDict())
        source = name or raw.get("name") or os.path.basename(self.dir)
        self.name = normalize_name(source) or "app"
        self._plans = {}

    def _enabled_services(self, services):
        """Drop the services whose profiles were not enabled"""
        if not self.enabled_profiles:
            enabled = [service for (service, config) in services.items()
                       if not self._service_profiles(config)]
            return OrderedDict((service, services[service])
                               for service in enabled)
        star = "*" in self.enabled_profiles
        result = OrderedDict()
        for (service, config) in services.items():
            declared = self._service_profiles(config)
            if not declared or star or \
                    any(item in self.enabled_profiles for item in declared):
                result[service] = config
        return result

    @staticmethod
    def _service_profiles(config):
        """The profiles a service declares, empty when always enabled"""
        if not isinstance(config, dict):
            return []
        declared = config.get("profiles")
        if isinstance(declared, (list, tuple)):
            return [str(item) for item in declared]
        if declared:
            return [str(declared)]
        return []

    def all_services(self):
        """Every service of the file, including the disabled profiles"""
        return self.file.services()

    def profiles(self):
        """The profile names declared by the file"""
        result = []
        for config in self.file.services().values():
            for item in self._service_profiles(config):
                if item not in result:
                    result.append(item)
        return result

    def plan(self, service):
        """Normalized plan of a service, computed once"""
        if service not in self._plans:
            if service not in self.services:
                raise ComposeError("no such service: %s" % service)
            plan = normalize_service(
                self.name, service, self.services[service], self.dir,
                self.volume_defs(), self.resolve_env, self.resolve_paths)
            plan["dns_hosts"] = self.host_aliases()
            self._plans[service] = plan
        return self._plans[service]

    def has_custom_image(self, service):
        """True when the service pins its own image name

        docker compose down --rmi local keeps exactly these: an image field
        sets a custom tag, an image built by compose has none.
        """
        config = self.services.get(service)
        return bool(isinstance(config, dict) and config.get("image"))

    def volume_defs(self):
        """Top-level named volume declarations"""
        return self.file.volume_defs()
    def volume_names(self):
        """Mapping of compose volume keys to udocker volume names"""
        declared = self.volume_defs()
        result = OrderedDict()
        for source in declared:
            result[str(source)] = volume_name(self.name, source, declared)
        return result

    def external_volumes(self):
        """Names of the volumes declared external"""
        declared = self.volume_defs()
        result = []
        for source in declared:
            definition = declared.get(source)
            if isinstance(definition, dict) and definition.get("external"):
                result.append(volume_name(self.name, source, declared))
        return result

    def container_name(self, service):
        """Container name of a service"""
        return self.plan(service)["container_name"]

    def host_aliases(self):
        """Docker compose service DNS, emulated with /etc/hosts entries

        Every container shares the host network stack and listens on the
        same loopback, so every service name, replica container name and
        network alias points at 127.0.0.1 in the container hosts files.
        """
        names = []
        for service in self.services:
            config = self.services.get(service)
            config = config if isinstance(config, dict) else {}
            candidates = [service]
            custom = str(config.get("container_name") or "")
            if custom:
                candidates.append(custom)
            else:
                replicas = parse_replicas(config.get("deploy"), service)
                candidates.extend(replica_names(self.name, service,
                                                replicas))
            candidates.extend(service_aliases(config))
            for name in candidates:
                if name and name not in names:
                    names.append(name)
        return ["%s:127.0.0.1" % name for name in names]

    def container_names(self, service, replicas=None):
        """Container names of a service, the custom name when it is set"""
        plan = self.plan(service)
        if plan["container_name"] != container_name(self.name, service):
            return [plan["container_name"]]
        count = plan["replicas"] if replicas is None else replicas
        return replica_names(self.name, service, count)

    def replicas(self, service):
        """Replica count declared for a service in the compose file"""
        return self.plan(service)["replicas"]

    def select(self, selected=None):
        """Validate and return the requested services, or all of them"""
        if not selected:
            return list(self.services)
        for name in selected:
            if name not in self.services:
                if name in self.file.services():
                    raise ComposeError("service %s is disabled by its profiles"
                                       " (enable it with --profile)" % name)
                raise ComposeError("no such service: %s" % name)
        return list(selected)

    def order(self, selected=None):
        """Services in depends_on order, dependencies first"""
        self.select(selected)
        return topo_sort(self.services, selected)


def find_compose_file(directory="."):
    """Return the first compose file found in a directory, or an empty str"""
    for name in COMPOSE_FILES:
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            return path
    return ""


def child_arguments(args):
    """The udocker command line used for every child process"""
    return child_argv(["--repo=" + str(Config.conf["topdir"])] +
                      list(args))


def _terminate(proc):
    """Terminate a child process and close its output pipe"""
    try:
        proc.terminate()
    except OSError:
        pass
    deadline = time.time() + 1.0
    while proc.poll() is None and time.time() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.stdout.close()
    except (IOError, OSError, AttributeError):
        pass


def kill_active():
    """Terminate the child processes left running, used on Ctrl-C"""
    with _ACTIVE_LOCK:
        procs = list(_ACTIVE)
        del _ACTIVE[:]
    for proc in procs:
        _terminate(proc)


def _udocker(args, stream=False, consumer=None):
    """Run a udocker child command and capture its output.

    This is the only place where subprocesses are started: the environment
    is inherited, no shell is involved and stdout and stderr are merged.
    With stream=True the output lines are handed to consumer (printed as they
    arrive when it is None) and the call blocks until the child exits.
    """
    argv = child_arguments(args)
    Msg().out("Debug: exec: %s" % " ".join(argv), l=Msg.DBG)
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            universal_newlines=True)
    with _ACTIVE_LOCK:
        _ACTIVE.append(proc)
    output = []
    try:
        if stream:
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                output.append(line)
                if consumer is None:
                    Msg().out(line.rstrip("\n"))
                else:
                    consumer(line.rstrip("\n"))
            proc.wait()
        else:
            (text, dummy) = proc.communicate()
            output.append(text or "")
        return (proc.returncode, "".join(output))
    finally:
        with _ACTIVE_LOCK:
            if proc in _ACTIVE:
                _ACTIVE.remove(proc)
        if proc.poll() is None:
            _terminate(proc)


def _parse_json_records(text):
    """Parse a JSON array or docker-style newline delimited JSON records"""
    text = text.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    records = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            raise ComposeError("cannot parse the container list")
        if isinstance(record, dict):
            records.append(record)
    return records


def list_containers():
    """Return the containers of the repository as parsed JSON records"""
    (status, output) = _udocker(["ps", "-a", "--format=json"])
    if status != 0:
        raise ComposeError("cannot list containers: %s" % output.strip())
    return _parse_json_records(output)


def record_field(record, name, default=""):
    """Read a field from an udocker or a docker ps record"""
    if name in record:
        return record[name]
    aliases = {"name": "Names", "status": "State", "container_id": "ID",
               "image": "Image"}
    alias = aliases.get(name)
    if alias and alias in record:
        return record[alias]
    return default


def record_labels(record):
    """Labels of a ps record, its Labels field is a comma separated list"""
    labels = {}
    for item in str(record_field(record, "Labels") or "").split(","):
        if "=" in item:
            (key, value) = item.split("=", 1)
            labels[key.strip()] = value.strip()
    return labels


def container_index(containers):
    """Map every container name to its ps record"""
    index = {}
    for container in containers:
        for name in str(record_field(container, "name")).split(","):
            if name:
                index[name] = container
    return index


def _existing_names(project, service, index):
    """Existing containers of a service, ordered by replica number"""
    plan = project.plan(service)
    if plan["container_name"] != container_name(project.name, service):
        custom = plan["container_name"]
        return [custom] if custom in index else []
    prefix = replica_prefix(project.name, service)
    found = [name for name in index
             if name.startswith(prefix) and name[len(prefix):].isdigit()]
    return sorted(found, key=lambda name: int(name[len(prefix):]))


def _service_containers(project, service, index):
    """Existing containers of a service, the base name when none exists"""
    return _existing_names(project, service, index) or \
        [project.plan(service)["container_name"]]


def _service_of_name(project, name, record=None):
    """The service a project container name belongs to, empty if unknown"""
    if record is not None:
        service = record_labels(record).get(SERVICE_LABEL, "")
        if service:
            return service
    for service in project.services:
        if project.plan(service)["container_name"] == name:
            return service
    prefix = project.name + "_"
    if not name.startswith(prefix):
        return ""
    (service, separator, number) = name[len(prefix):].rpartition("_")
    if not separator or not number.isdigit() or not service:
        return ""
    return service


def orphan_names(project, index):
    """Names of project containers that no enabled service describes

    Containers created with compose labels are matched by project and
    service labels; only legacy containers without labels fall back to the
    name prefix, so a project name that is a prefix of another project
    cannot delete its containers.
    """
    result = []
    for name in index:
        labels = record_labels(index[name])
        project_label = labels.get(PROJECT_LABEL)
        if project_label:
            if project_label != project.name:
                continue
            service = labels.get(SERVICE_LABEL, "")
            if service and service in project.services:
                continue
            result.append(name)
            continue
        prefix = project.name + "_"
        if not name.startswith(prefix):
            continue
        service = _service_of_name(project, name)
        if not service or service not in project.services:
            result.append(name)
    return sorted(result)


def _tail_options(tail):
    """The --tail options for the udocker logs command"""
    if tail is None:
        return []
    return ["--tail=" + str(tail)]


def _line_consumer(prefixes, name):
    """A log line consumer that prefixes every line with the container name"""
    if prefixes is None:
        return None
    return lambda line: Msg().out(prefixes.prefix(name) + line)


def stream_logs(names, tail=None, extra=(), prefixes=None):
    """Follow the logs of one or several containers concurrently.

    Multiple services are followed in threads; each line is prefixed with the
    container name like docker compose (prefixes is the shared prefix
    formatter, no prefix is added when it is None). extra holds the time
    filtering options (--since/--until/--timestamps) passed to udocker logs.
    """
    base = ["logs"] + _tail_options(tail) + list(extra)
    if len(names) == 1:
        _udocker(base + ["-f", names[0]], stream=True,
                 consumer=_line_consumer(prefixes, names[0]))
        return
    threads = []
    try:
        for name in names:
            thread = threading.Thread(
                target=_follow_one,
                args=(base + ["-f", name], _line_consumer(prefixes, name)))
            thread.daemon = True
            thread.start()
            threads.append(thread)
        while True:
            running = [thread for thread in threads if thread.is_alive()]
            if not running:
                break
            running[0].join(0.2)
    finally:
        kill_active()


def _follow_one(args, consumer=None):
    """Follow one container log; errors of one thread do not stop others"""
    try:
        _udocker(args, stream=True, consumer=consumer)
    except (OSError, ValueError) as error:
        Msg().err("Error: cannot follow logs:", str(error))


DOCKER_OPTIONS = {
    "": {
        "--all-resources": "flag", "--ansi": "value",
        "--compatibility": "flag", "--dry-run": "flag", "--env-file": "list",
        "--file": "list", "--parallel": "value", "--profile": "list",
        "--progress": "value", "--project-directory": "value",
        "--project-name": "value"
    },
    "attach": {
        "--detach-keys": "value", "--dry-run": "flag", "--index": "value",
        "--no-stdin": "flag", "--sig-proxy": "flag"
    },
    "bridge": {
        "--dry-run": "flag"
    },
    "build": {
        "--build-arg": "list", "--builder": "value", "--check": "flag",
        "--dry-run": "flag", "--memory": "value", "--no-cache": "flag",
        "--print": "flag", "--provenance": "value", "--pull": "flag",
        "--push": "flag", "--quiet": "flag", "--sbom": "value",
        "--ssh": "value", "--with-dependencies": "flag"
    },
    "commit": {
        "--author": "value", "--change": "list", "--dry-run": "flag",
        "--index": "value", "--message": "value", "--pause": "flag"
    },
    "config": {
        "--dry-run": "flag", "--environment": "flag", "--format": "value",
        "--hash": "value", "--images": "flag",
        "--lock-image-digests": "flag", "--models": "flag",
        "--networks": "flag", "--no-consistency": "flag",
        "--no-env-resolution": "flag", "--no-interpolate": "flag",
        "--no-normalize": "flag", "--no-path-resolution": "flag",
        "--output": "value", "--profiles": "flag", "--quiet": "flag",
        "--resolve-image-digests": "flag", "--services": "flag",
        "--variables": "flag", "--volumes": "flag"
    },
    "cp": {
        "--all": "flag", "--archive": "flag", "--dry-run": "flag",
        "--follow-link": "flag", "--index": "value"
    },
    "create": {
        "--build": "flag", "--dry-run": "flag", "--force-recreate": "flag",
        "--no-build": "flag", "--no-recreate": "flag", "--pull": "value",
        "--quiet-pull": "flag", "--remove-orphans": "flag",
        "--scale": "list", "--yes": "flag"
    },
    "down": {
        "--dry-run": "flag", "--remove-orphans": "flag", "--rmi": "value",
        "--timeout": "value", "--volumes": "flag"
    },
    "events": {
        "--dry-run": "flag", "--json": "flag", "--since": "value",
        "--until": "value"
    },
    "exec": {
        "--detach": "flag", "--dry-run": "flag", "--env": "list",
        "--index": "value", "--no-tty": "flag", "--privileged": "flag",
        "--user": "value", "--workdir": "value"
    },
    "export": {
        "--dry-run": "flag", "--index": "value", "--output": "value"
    },
    "images": {
        "--dry-run": "flag", "--format": "value", "--quiet": "flag"
    },
    "kill": {
        "--dry-run": "flag", "--remove-orphans": "flag", "--signal": "value"
    },
    "logs": {
        "--dry-run": "flag", "--follow": "flag", "--index": "value",
        "--no-color": "flag", "--no-log-prefix": "flag", "--since": "value",
        "--tail": "value", "--timestamps": "flag", "--until": "value"
    },
    "ls": {
        "--all": "flag", "--dry-run": "flag", "--filter": "list",
        "--format": "value", "--quiet": "flag"
    },
    "pause": {
        "--dry-run": "flag"
    },
    "port": {
        "--dry-run": "flag", "--index": "value", "--protocol": "value"
    },
    "ps": {
        "--all": "flag", "--dry-run": "flag", "--filter": "value",
        "--format": "value", "--no-trunc": "flag", "--orphans": "flag",
        "--quiet": "flag", "--services": "flag", "--status": "list"
    },
    "publish": {
        "--app": "flag", "--dry-run": "flag", "--oci-version": "value",
        "--resolve-image-digests": "flag", "--with-env": "flag",
        "--yes": "flag"
    },
    "pull": {
        "--dry-run": "flag", "--ignore-buildable": "flag",
        "--ignore-pull-failures": "flag", "--include-deps": "flag",
        "--policy": "value", "--quiet": "flag"
    },
    "push": {
        "--dry-run": "flag", "--ignore-missing": "flag",
        "--include-deps": "flag", "--quiet": "flag"
    },
    "restart": {
        "--dry-run": "flag", "--no-deps": "flag", "--timeout": "value"
    },
    "rm": {
        "--dry-run": "flag", "--force": "flag", "--stop": "flag",
        "--volumes": "flag"
    },
    "run": {
        "--build": "flag", "--cap-add": "list", "--cap-drop": "list",
        "--detach": "flag", "--dry-run": "flag", "--entrypoint": "value",
        "--env": "list", "--env-from-file": "list", "--interactive": "flag",
        "--label": "list", "--name": "value", "--no-deps": "flag",
        "--no-recreate": "flag", "--no-tty": "flag", "--publish": "list",
        "--pull": "value", "--quiet": "flag", "--quiet-build": "flag",
        "--quiet-pull": "flag", "--remove-orphans": "flag", "--rm": "flag",
        "--service-ports": "flag", "--use-aliases": "flag",
        "--user": "value", "--volume": "list", "--workdir": "value"
    },
    "scale": {
        "--dry-run": "flag", "--no-deps": "flag"
    },
    "start": {
        "--dry-run": "flag", "--wait": "flag", "--wait-timeout": "value"
    },
    "stats": {
        "--aggregate": "flag", "--all": "flag", "--all-projects": "flag",
        "--dry-run": "flag", "--format": "value", "--no-stream": "flag",
        "--no-trunc": "flag"
    },
    "stop": {
        "--dry-run": "flag", "--timeout": "value"
    },
    "top": {
        "--dry-run": "flag"
    },
    "unpause": {
        "--dry-run": "flag"
    },
    "up": {
        "--abort-on-container-exit": "flag",
        "--abort-on-container-failure": "flag",
        "--always-recreate-deps": "flag", "--attach": "list",
        "--attach-dependencies": "flag", "--build": "flag",
        "--detach": "flag", "--dry-run": "flag", "--exit-code-from": "value",
        "--force-recreate": "flag", "--menu": "flag", "--no-attach": "list",
        "--no-build": "flag", "--no-color": "flag", "--no-deps": "flag",
        "--no-log-prefix": "flag", "--no-recreate": "flag",
        "--no-start": "flag", "--pull": "value", "--quiet-build": "flag",
        "--quiet-pull": "flag", "--remove-orphans": "flag",
        "--renew-anon-volumes": "flag", "--scale": "list",
        "--timeout": "value", "--timestamps": "flag", "--wait": "flag",
        "--wait-timeout": "value", "--watch": "flag", "--yes": "flag"
    },
    "version": {
        "--dry-run": "flag", "--format": "value", "--short": "flag"
    },
    "volumes": {
        "--dry-run": "flag", "--format": "value", "--quiet": "flag"
    },
    "wait": {
        "--down-project": "flag", "--dry-run": "flag"
    },
    "watch": {
        "--dry-run": "flag", "--no-up": "flag", "--prune": "flag",
        "--quiet": "flag"
    },
}

SHORT_ALIASES = {
    "": {
        "-f": "--file", "-p": "--project-name"
    },
    "build": {
        "-m": "--memory", "-q": "--quiet"
    },
    "commit": {
        "-a": "--author", "-c": "--change", "-m": "--message",
        "-p": "--pause"
    },
    "config": {
        "-o": "--output", "-q": "--quiet"
    },
    "cp": {
        "-a": "--archive", "-L": "--follow-link"
    },
    "create": {
        "-y": "--yes"
    },
    "down": {
        "-t": "--timeout", "-v": "--volumes"
    },
    "exec": {
        "-d": "--detach", "-e": "--env", "-T": "--no-tty",
        "-u": "--user", "-w": "--workdir"
    },
    "export": {
        "-o": "--output"
    },
    "images": {
        "-q": "--quiet"
    },
    "kill": {
        "-s": "--signal"
    },
    "logs": {
        "-f": "--follow", "-n": "--tail", "-t": "--timestamps"
    },
    "ls": {
        "-a": "--all", "-q": "--quiet"
    },
    "ps": {
        "-a": "--all", "-q": "--quiet"
    },
    "publish": {
        "-y": "--yes"
    },
    "pull": {
        "-q": "--quiet"
    },
    "push": {
        "-q": "--quiet"
    },
    "restart": {
        "-t": "--timeout"
    },
    "rm": {
        "-f": "--force", "-s": "--stop", "-v": "--volumes"
    },
    "run": {
        "-d": "--detach", "-e": "--env", "-i": "--interactive",
        "-l": "--label", "-T": "--no-tty", "-p": "--publish",
        "-q": "--quiet", "-P": "--service-ports", "-u": "--user",
        "-v": "--volume", "-w": "--workdir"
    },
    "stats": {
        "-a": "--all"
    },
    "stop": {
        "-t": "--timeout"
    },
    "up": {
        "-d": "--detach", "-V": "--renew-anon-volumes",
        "-t": "--timeout", "-w": "--watch", "-y": "--yes"
    },
    "version": {
        "-f": "--format"
    },
    "volumes": {
        "-q": "--quiet"
    },
}

COMPOSE_VERSION = "v5.7.0"
OPTIONAL_VALUE_OPTIONS = {}

ROOT_ONLY_OPTIONS = {
    ("build", "--memory"): "cgroup memory limits for the build container",
    ("exec", "--privileged"): "extended privileges",
    ("run", "--cap-add"): "Linux capabilities",
    ("run", "--cap-drop"): "Linux capabilities",
}

NOT_APPLICABLE_OPTIONS = {
    ("build", "--check"): "checking the build configuration",
    ("build", "--builder"): "BuildKit builders",
    ("build", "--print"): "printing an equivalent bake file",
    ("build", "--provenance"): "build provenance attestations",
    ("build", "--sbom"): "SBOM attestations",
    ("build", "--ssh"): "forwarding SSH agents into builds",
    ("commit", "--change"): "applying Dockerfile instructions",
    ("config", "--lock-image-digests"): "pinning image digests",
    ("config", "--models"): "compose models",
    ("config", "--resolve-image-digests"): "resolving image digests",
    ("config", "--variables"): "compose model variables",
    ("stats", "--aggregate"): "aggregating resource usage per project",
    ("stats", "--all-projects"): "showing other projects",
    ("up", "--abort-on-container-exit"): "aborting on container exit",
    ("up", "--abort-on-container-failure"): "aborting on container failure",
    ("up", "--exit-code-from"): "returning one service exit code",
    ("up", "--renew-anon-volumes"): "anonymous volumes",
}

NOT_APPLICABLE_COMMANDS = {
    "attach": "attach is per container rootless: udocker compose logs -f"
              " or udocker attach <container>",
    "bridge": "converting compose files to Kubernetes manifests is not"
              " part of a rootless container runtime",
    "publish": "publishing a compose application as an OCI artifact is not"
               " supported",
}


WATCH_INTERVAL = 1.0
WATCH_ACTIONS = ("sync", "sync+restart", "rebuild", "rebuild+sync")


def _remove_orphans(project, index):
    """Remove the project containers that are not in the compose file"""
    for name in orphan_names(project, index):
        Msg().out("Info: removing orphan container: %s" % name, l=Msg.INF)
        _udocker(["rm", "-f", name])


def _inspect_field(name, template):
    """Run udocker inspect -f and return the stripped output"""
    (status, output) = _udocker(["inspect", "-f", template, name])
    if status != 0:
        return ""
    return output.strip()


def _wait_healthy(name, timeout=0):
    """Wait until a container reports healthy; no timeout by default

    docker compose waits until the health status settles (start_period
    and retries bound it) and gives up when the container turns unhealthy
    or is no longer running, so no fixed timeout is applied unless
    --wait-timeout asks for one.
    """
    deadline = time.time() + timeout if timeout else None
    while deadline is None or time.time() < deadline:
        status = _inspect_field(name, "{{.State.Health.Status}}")
        if status == "healthy":
            return True
        if status == "unhealthy":
            return False
        if not status and _inspect_field(
                name, "{{.State.Status}}") in ("exited", "dead"):
            return False
        time.sleep(0.5)
    return False


def _wait_running(name, timeout=0):
    """Wait until a container is running (used by compose up --wait)"""
    deadline = time.time() + timeout if timeout else None
    while deadline is None or time.time() < deadline:
        status = _inspect_field(name, "{{.State.Status}}")
        if status == "running":
            return True
        if status in ("exited", "dead"):
            return False
        time.sleep(0.5)
    return False


def option_kind(page, name):
    """The kind of an option for one compose command page or None"""
    table = DOCKER_OPTIONS.get(page) or {}
    if name in table:
        return table[name]
    return DOCKER_OPTIONS[""].get(name)


def canonical_option(page, flag):
    """Resolve a short option to its long name for a page, None if unknown"""
    name = flag
    if not name.startswith("--"):
        aliases = SHORT_ALIASES.get(page) or {}
        name = aliases.get(flag) or SHORT_ALIASES[""].get(flag)
        if name is None:
            return None
    if option_kind(page, name) is None:
        return None
    return name


def unsupported_state(page, name):
    """root-only / n-a state of an option, empty when it is supported"""
    if (page, name) in ROOT_ONLY_OPTIONS:
        return "root-only"
    if (page, name) in NOT_APPLICABLE_OPTIONS:
        return "n-a"
    return ""


def unsupported_error(page, name):
    """The explicit error message of a root-only or not applicable option"""
    where = "compose %s" % page if page else "compose"
    state = unsupported_state(page, name)
    if state == "root-only":
        return ("option %s of '%s' requires root privileges: %s are not"
                " available to a rootless runtime (see: udocker %s --help)"
                % (name, where, ROOT_ONLY_OPTIONS[(page, name)], where))
    return ("option %s of '%s' is not applicable to rootless udocker: %s"
            " (see: udocker %s --help)"
            % (name, where, NOT_APPLICABLE_OPTIONS[(page, name)], where))


def parse_options(args, page="", stop_at_positional=False):
    """Parse the options of one compose command page.

    Every option that the real docker compose accepts for this page is
    recognized, so an unimplemented but applicable option never fails as
    "unknown option". Options may appear before or after the positional
    arguments, "--option=value" and "--option value" both work, and the
    short options of the page are mapped to their long name.
    """
    options = {}
    positional = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            positional.extend(args[index + 1:])
            break
        if not arg.startswith("-") or arg == "-":
            if stop_at_positional:
                positional.extend(args[index:])
                break
            positional.append(arg)
            index += 1
            continue
        (raw, separator, inline) = arg.partition("=")
        name = canonical_option(page, raw)
        if name is None:
            raise ComposeError("unknown option: %s (see: udocker compose %s"
                               "--help)" % (arg, (page + " ") if page else ""))
        if unsupported_state(page, name):
            raise ComposeError(unsupported_error(page, name))
        kind = option_kind(page, name)
        if kind == "flag":
            if separator:
                if inline not in ("true", "false"):
                    raise ComposeError("option %s does not take a value: %s"
                                       % (name, arg))
                options[name] = inline == "true"
            else:
                options[name] = True
            index += 1
            continue
        if separator:
            value = inline
        elif index + 1 < len(args) and not (
                name in OPTIONAL_VALUE_OPTIONS and
                str(args[index + 1]).startswith("-")):
            index += 1
            value = args[index]
        elif name in OPTIONAL_VALUE_OPTIONS:
            value = OPTIONAL_VALUE_OPTIONS[name]
        else:
            raise ComposeError("option %s requires a value" % name)
        if value == "":
            raise ComposeError("option %s requires a value" % name)
        if kind == "list":
            options.setdefault(name, []).append(value)
        else:
            options[name] = value
        index += 1
    return (options, positional)


def _option_text(options, flag, default=None):
    """The last value of an option, None when it is not present"""
    value = options.get(flag)
    if isinstance(value, (list, tuple)):
        value = value[-1] if value else None
    return default if value is None else value


def _option_list(options, flag):
    """The values of a repeatable option, always a list"""
    value = options.get(flag)
    if value is None or value is False:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _option_int(options, flag, default=None):
    """An integer option value, a compose error on a bad number"""
    value = _option_text(options, flag)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ComposeError("invalid %s value: %s" % (flag, value))


def _env_compose_files():
    """Compose files listed in the COMPOSE_FILE environment variable"""
    value = os.environ.get("COMPOSE_FILE", "")
    if not value.strip():
        return []
    separator = os.environ.get("COMPOSE_PATH_SEPARATOR") or os.pathsep
    return [path for path in value.split(separator) if path]


def _env_project_name():
    """Project name from the COMPOSE_PROJECT_NAME environment variable"""
    return os.environ.get("COMPOSE_PROJECT_NAME") or None


def _env_profiles():
    """Profile names enabled by the COMPOSE_PROFILES environment variable"""
    value = os.environ.get("COMPOSE_PROFILES", "")
    return [item.strip() for item in value.split(",") if item.strip()]


def _scale_map(items):
    """Parse SERVICE=NUM arguments into an ordered mapping"""
    result = OrderedDict()
    for item in items:
        text = str(item)
        (service, separator, value) = text.partition("=")
        service = service.strip()
        try:
            count = int(value)
        except (TypeError, ValueError):
            raise ComposeError("invalid scale value: %s (use SERVICE=NUM)"
                               % text)
        if not separator or not service or count < 0:
            raise ComposeError("invalid scale value: %s (use SERVICE=NUM)"
                               % text)
        result[service] = count
    return result


def _replicas(project, service, scales):
    """Desired replica count of a service: --scale, then deploy.replicas"""
    if service in scales:
        return scales[service]
    return project.replicas(service)


def _check_scale(project, scales):
    """Reject an unknown service and scaling a fixed container_name"""
    for (service, count) in scales.items():
        if service not in project.services:
            if service in project.file.services():
                raise ComposeError("service %s is disabled by its profiles"
                                   " (enable it with --profile)" % service)
            raise ComposeError("no such service: %s" % service)
        if count > 1 and project.plan(service)["container_name"] != \
                container_name(project.name, service):
            raise ComposeError("service %s uses container_name and cannot be"
                               " scaled" % service)


def _option_index(options, default=None):
    """The --index replica number, validated when it is present"""
    number = _option_int(options, "--index", default)
    if number is not None and number < 1:
        raise ComposeError("invalid --index value: %s" % number)
    return number


def _instance_name(project, service, number=1):
    """Container name of one replica of a service"""
    plan = project.plan(service)
    if plan["container_name"] != container_name(project.name, service):
        if number != 1:
            raise ComposeError("service %s uses container_name: there is no"
                               " replica %d" % (service, number))
        return plan["container_name"]
    return replica_prefix(project.name, service) + str(number)


def _load_project(options):
    """Load the compose file selected by the global and command options"""
    files = _option_list(options, "--file") or _env_compose_files()
    if files:
        for path in files:
            if not os.path.isfile(path):
                raise ComposeError("compose file not found: %s" % path)
    else:
        path = find_compose_file()
        if not path:
            raise ComposeError("no compose file found in %s (tried: %s)"
                               % (os.getcwd(), ", ".join(COMPOSE_FILES)))
        files = [path]
    directory = _option_text(options, "--project-directory")
    if directory:
        directory = os.path.abspath(directory)
        if not os.path.isdir(directory):
            raise ComposeError("project directory not found: %s" % directory)
    profiles = _option_list(options, "--profile")
    profiles.extend(item for item in _env_profiles()
                    if item not in profiles)
    return ComposeProject(
        files,
        name=(_option_text(options, "--project-name") or
              _env_project_name()),
        directory=directory,
        env_files=_option_list(options, "--env-file"),
        profiles=profiles,
        interpolate=not options.get("--no-interpolate"),
        resolve_env=not options.get("--no-env-resolution"),
        resolve_paths=not options.get("--no-path-resolution"))


def completion_services(argv):
    """Service names of the project described by a compose command line"""
    args = list(argv)
    while args and args[-1].startswith("-"):
        args.pop()
    (global_options, rest) = parse_options(args, "", True)
    page = rest[0] if rest else ""
    (command_options, dummy) = parse_options(rest[1:], page, True)
    options = dict(global_options)
    options.update(command_options)
    return list(_load_project(options).services)


def _record_status(record):
    """Lowercase status of a container record from udocker ps"""
    return str(record_field(record, "status")).lower()


def _record_running(record):
    """True when the container record describes a running container"""
    return _record_status(record) in ("running", "paused", "restarting")


def _selected_order(project, selected, no_deps=False):
    """Service start order, dependencies first unless --no-deps is used"""
    if no_deps:
        project.select(selected)
        return list(selected)
    return project.order(selected)


def _check_external_volumes(project):
    """Fail early when a declared external volume does not exist"""
    for name in project.external_volumes():
        if not os.path.isdir(os.path.join(str(Config.conf["topdir"]),
                                          "volumes", name, "_data")):
            raise ComposeError("external volume does not exist: %s" % name)


def _build_services(project, services, options, progress=None):
    """Build the services that declare a build section, True on success"""
    extra = ["--build-arg=" + item
             for item in _option_list(options, "--build-arg")]
    for service in services:
        plan = project.plan(service)
        build = build_arguments(plan, extra)
        if not build:
            continue
        resource = "Image " + plan["image"]
        if progress is not None:
            progress.event(resource, "Building")
        (status, output) = _udocker(build)
        if status != 0:
            if progress is not None:
                lines = output.strip().splitlines()
                progress.event(resource, "Error", "error",
                               lines[-1] if lines else "build failed")
            Msg().err("Error: build failed for service:", service)
            if output.strip():
                Msg().err(output.rstrip("\n"))
            return False
        if progress is not None:
            progress.event(resource, "Built", "done")
        if options.get("--push"):
            (status, output) = _udocker(["push", plan["image"]])
            if status != 0:
                Msg().err("Error: push failed for service:", service)
                if output.strip():
                    Msg().err(output.rstrip("\n"))
                return False
    return True


def _image_present(image):
    """True when the image already exists in the udocker repository"""
    spec = str(image)
    (repository, separator, tag) = spec.rpartition(":")
    if not separator or "/" in tag or not tag:
        (repository, tag) = (spec, "latest")
    path = os.path.join(str(Config.conf["topdir"]), "repos", repository, tag)
    return os.path.isdir(path)


_PULL_LAYER_RE = re.compile(
    r"^([0-9a-f]{12,64}): (Pulling fs layer|Downloading|"
    r"Verifying Checksum|Download complete|Extracting|Pull complete|"
    r"Already exists)$")
_PULL_LAYER_DONE = ("Download complete", "Pull complete", "Already exists")


def _pull_layer_event(progress, parent, line):
    """Report one udocker pull layer line as a layer event of the image"""
    match = _PULL_LAYER_RE.match(line)
    if match is None:
        return None
    (layer, text) = match.groups()
    if progress is not None:
        status = "done" if text in _PULL_LAYER_DONE else "working"
        progress.event(layer, text, status, parent=parent)
    return None


def _pull_services(project, services, options, progress=None):
    """Pull the images of the services, True when every pull worked"""
    policy = _option_text(options, "--policy", "missing")
    ignore = bool(options.get("--ignore-pull-failures"))
    quiet = bool(options.get("--quiet-pull"))
    for service in services:
        plan = project.plan(service)
        if options.get("--ignore-buildable") and plan["build"]:
            continue
        image = plan["image"]
        if policy != "always" and _image_present(image):
            continue
        resource = "Image " + image
        if progress is not None:
            progress.event(resource, "Pulling")
        if quiet:
            (status, output) = _udocker(["pull", image])
        else:
            def consume(line):
                return _pull_layer_event(progress, resource, line)
            (status, output) = _udocker(["pull", image], stream=True,
                                        consumer=consume)
        if status == 0:
            if progress is not None:
                progress.event(resource, "Pulled", "done")
            continue
        lines = (output if isinstance(output, list)
                 else output.strip().splitlines())
        if progress is not None:
            progress.event(resource, "Error", "error",
                           lines[-1] if lines else "pull failed")
        if ignore:
            _warn("cannot pull image: %s" % image)
            continue
        Msg().err("Error: cannot pull image:", image)
        if lines:
            Msg().err("\n".join(lines))
        return False
    return True


def _wait_services(project, services, timeout, names=None, progress=None):
    """Wait until every container of the services is running or healthy"""
    index = container_index(list_containers())
    for service in services:
        plan = project.plan(service)
        test = (plan.get("healthcheck") or {}).get("test") or []
        healthy = bool(test) and test[0] != "NONE"
        wanted = (names or {}).get(service) or \
            _service_containers(project, service, index)
        for name in wanted:
            resource = "Container " + name
            if progress is not None:
                progress.event(resource, "Waiting")
            ok = _wait_healthy(name, timeout) if healthy else \
                _wait_running(name, timeout)
            if not ok:
                if progress is not None:
                    progress.event(resource, "Error", "error",
                                   "container is not ready")
                Msg().err("Error: container is not ready:", name)
                return False
            if progress is not None:
                progress.event(resource, "Healthy", "done")
    return True


def _release_extra(project, service, count, index, progress=None):
    """Stop and remove the replicas above count; True on success"""
    extra = _existing_names(project, service, index)[count:]
    for name in reversed(extra):
        resource = "Container " + name
        if progress is not None:
            progress.event(resource, "Stopping")
        _udocker(["stop", name])
        if progress is not None:
            progress.event(resource, "Stopped", "done")
            progress.event(resource, "Removing")
        (status, dummy) = _udocker(["rm", "-f", name])
        if status != 0:
            Msg().err("Error: cannot remove container:", name)
            return False
        if progress is not None:
            progress.event(resource, "Removed", "done")
    return True


def _ensure_container(project, service, options, index, name=None,
                      progress=None):
    """Create and start one service container; returns (ok, name)"""
    plan = project.plan(service)
    name = name or plan["container_name"]
    resource = "Container " + name
    record = index.get(name)
    recreate = record is not None and bool(options.get("--force-recreate"))
    if recreate:
        if progress is not None:
            progress.event(resource, "Recreate")
        _udocker(["rm", "-f", name])
        record = None
    if record is None:
        if progress is not None:
            progress.event(resource, "Creating")
        labels = compose_labels(project.name, service,
                                container_number(project.name, service, name))
        (status, output) = _udocker(create_arguments(plan, name, labels))
        if status != 0:
            if progress is not None:
                lines = output.strip().splitlines()
                progress.event(resource, "Error", "error",
                               lines[-1] if lines else "cannot create")
            Msg().err("Error: cannot create container:", name)
            return (False, name)
        if progress is not None:
            progress.event(resource, "Recreated" if recreate else "Created",
                           "done")
    elif _record_running(record):
        if progress is not None:
            progress.event(resource, "Running", "done")
        return (True, name)
    if progress is not None:
        progress.event(resource, "Starting")
    (status, output) = _udocker(run_arguments(plan, name))
    if status != 0:
        if progress is not None:
            lines = output.strip().splitlines()
            progress.event(resource, "Error", "error",
                           lines[-1] if lines else "cannot start")
        Msg().err("Error: cannot start container:", name)
        return (False, name)
    if progress is not None:
        progress.event(resource, "Started", "done")
    return (True, name)


def _create_container(project, service, options, index, name=None,
                      progress=None):
    """Create one service container without starting it; (ok, name)"""
    plan = project.plan(service)
    name = name or plan["container_name"]
    resource = "Container " + name
    record = index.get(name)
    if record is not None:
        if options.get("--force-recreate"):
            if progress is not None:
                progress.event(resource, "Recreate")
            _udocker(["rm", "-f", name])
            record = None
        else:
            if progress is not None:
                progress.event(resource, "Running" if
                               _record_running(record) else "Created",
                               "done")
            return (True, name)
    if progress is not None:
        progress.event(resource, "Creating")
    labels = compose_labels(project.name, service,
                            container_number(project.name, service, name))
    (status, output) = _udocker(create_arguments(plan, name, labels))
    if status != 0:
        if progress is not None:
            lines = output.strip().splitlines()
            progress.event(resource, "Error", "error",
                           lines[-1] if lines else "cannot create")
        Msg().err("Error: cannot create container:", name)
        return (False, name)
    if progress is not None:
        progress.event(resource, "Created", "done")
    return (True, name)


def _start_service(project, service, count, options, index,
                   create_only=False, progress=None):
    """Bring a service to count replicas; returns (ok, names)"""
    if not _release_extra(project, service, count, index, progress):
        return (False, [])
    names = project.container_names(service, count)
    for name in names:
        if create_only:
            (ok, dummy) = _create_container(project, service, options, index,
                                            name, progress)
        else:
            (ok, dummy) = _ensure_container(project, service, options, index,
                                            name, progress)
        if not ok:
            return (False, names)
    return (True, names)


def _prepare_images(project, services, options, progress=None):
    """Build or pull the images that are missing, like docker compose

    docker compose builds a service image that is absent (or rebuilds it
    with --build, never with --no-build) and pulls a missing image of a
    service without a build section; --pull=always pulls even when the
    image is present and --pull=never never pulls.
    """
    policy = _option_text(options, "--pull", "missing")
    if policy not in ("always", "missing", "never"):
        raise ComposeError("invalid --pull value: %s (use always, missing"
                           " or never)" % policy)
    buildable = []
    build_services = [service for service in services
                      if project.plan(service)["build"]]
    if not options.get("--no-build"):
        for service in build_services:
            image = project.plan(service)["image"]
            if options.get("--build") or not _image_present(image):
                buildable.append(service)
    if buildable and not _build_services(project, buildable, options,
                                        progress):
        return False
    if policy == "never":
        return True
    pullable = [service for service in services
                if not project.plan(service)["build"]]
    if not pullable:
        return True
    pull_options = dict(options)
    pull_options["--policy"] = policy
    return _pull_services(project, pullable, pull_options, progress)


def _cmd_up(cli, options, rest):
    """compose up: build, create and start the project"""
    project = _load_project(options)
    _check_external_volumes(project)
    selected = project.select(rest)
    scales = _scale_map(_option_list(options, "--scale"))
    _check_scale(project, scales)
    detach = bool(options.get("--detach") or options.get("--wait"))
    progress = _progress(options, detach)
    progress.start("up")
    no_deps = bool(options.get("--no-deps"))
    order = _selected_order(project, selected, no_deps)
    if not _prepare_images(project, order, options, progress):
        progress.done(False)
        return cli.STATUS_ERROR
    start = container_index(list_containers())
    if options.get("--remove-orphans"):
        _remove_orphans(project, start)
        start = container_index(list_containers())
    create_only = bool(options.get("--no-start"))
    started = []
    wanted = OrderedDict()
    for service in order:
        plan = project.plan(service)
        if not no_deps:
            for dependency in plan.get("depends_on") or []:
                condition = (plan.get("depends_conditions") or {}).get(
                    dependency)
                if condition != "service_healthy":
                    continue
                dependency_test = (project.plan(dependency).get(
                    "healthcheck") or {}).get("test") or []
                if not dependency_test or dependency_test[0] == "NONE":
                    progress.done(False)
                    Msg().err("Error: service %s depends on %s with"
                              " condition service_healthy, but %s has no"
                              " healthcheck" % (service, dependency,
                                                dependency))
                    return cli.STATUS_ERROR
                dependency_names = wanted.get(dependency) or \
                    _service_containers(project, dependency, start)
                for dependency_name in dependency_names:
                    resource = "Container " + dependency_name
                    progress.event(resource, "Waiting")
                    if not _wait_healthy(dependency_name):
                        progress.event(resource, "Error", "error",
                                       "dependency is not healthy")
                        progress.done(False)
                        Msg().err("Error: dependency is not healthy:",
                                  dependency_name)
                        return cli.STATUS_ERROR
                    progress.event(resource, "Healthy", "done")
        count = _replicas(project, service, scales)
        (ok, names) = _start_service(project, service, count, options, start,
                                     create_only=create_only,
                                     progress=progress)
        if not ok:
            progress.done(False)
            return cli.STATUS_ERROR
        wanted[service] = names
        started.extend(names)
    if options.get("--wait"):
        timeout = _option_int(options, "--wait-timeout", 0)
        if not _wait_services(project, order, timeout, wanted, progress):
            progress.done(False)
            return cli.STATUS_ERROR
    if options.get("--watch"):
        rules = _watch_rules(project, order)
        progress.done(True)
        if not rules:
            _warn("no develop.watch rules: nothing to watch")
            return cli.STATUS_OK
        return _watch_loop(cli, project, rules, options)
    progress.done(True)
    if detach or create_only:
        return cli.STATUS_OK
    attach = _option_list(options, "--attach")
    no_attach = _option_list(options, "--no-attach")
    follow = []
    for service in order:
        if attach and service not in attach:
            continue
        if service in no_attach:
            continue
        follow.extend(wanted.get(service) or [])
    prefixes = LogPrefixes(enabled=not options.get("--no-log-prefix"),
                           color=_ansi_enabled(options))
    try:
        stream_logs(follow, extra=_log_options(options), prefixes=prefixes)
    except KeyboardInterrupt:
        Msg().out("Gracefully Stopping... press Ctrl+C again to force",
                  l=Msg.INF)
        kill_active()
    timeout = _option_int(options, "--timeout")
    for name in started:
        _udocker(["stop"] + _timeout_option(timeout) + [name])
    return cli.STATUS_OK


def _timeout_option(timeout, flag="--time"):
    """The udocker stop/restart timeout option, an empty list by default"""
    if timeout is None:
        return []
    return [flag + "=" + str(timeout)]


def _cmd_down(cli, options, rest):
    """compose down: stop and remove the project containers"""
    project = _load_project(options)
    services = project.select(rest) if rest else list(project.services)
    index = container_index(list_containers())
    progress = _progress(options, True)
    progress.start("down")
    status = _down_project(cli, project, options, services, index, progress)
    progress.done(status == cli.STATUS_OK)
    return status


def _down_project(cli, project, options, services, index, progress=None):
    """Stop and remove the project containers of the selected services"""
    names = []
    for service in services:
        names.extend(_existing_names(project, service, index))
    if options.get("--remove-orphans"):
        names.extend(orphan_names(project, index))
    timeout = _option_int(options, "--timeout")
    status = cli.STATUS_OK
    for name in names:
        if name not in index:
            continue
        resource = "Container " + name
        if progress is not None:
            progress.event(resource, "Stopping")
        _udocker(["stop"] + _timeout_option(timeout) + [name])
        if progress is not None:
            progress.event(resource, "Stopped", "done")
            progress.event(resource, "Removing")
        (result, output) = _udocker(["rm", "-f", name])
        if result != 0:
            if progress is not None:
                progress.event(resource, "Error", "error",
                               "cannot remove container")
            Msg().err("Error: cannot remove container:", name)
            status = cli.STATUS_ERROR
            continue
        if progress is not None:
            progress.event(resource, "Removed", "done")
    rmi = options.get("--rmi")
    if rmi:
        if rmi not in ("all", "local"):
            raise ComposeError("invalid --rmi value: %s (use all or local)"
                               % rmi)
        for service in services:
            if rmi == "local" and project.has_custom_image(service):
                continue
            image = project.plan(service)["image"]
            resource = "Image " + image
            if progress is not None:
                progress.event(resource, "Removing")
            (result, output) = _udocker(["rmi", image])
            if result != 0:
                if progress is not None:
                    progress.event(resource, "Error", "error",
                                   "cannot remove image")
                _warn("cannot remove image: %s" % image)
                continue
            if progress is not None:
                progress.event(resource, "Removed", "done")
    if options.get("--volumes"):
        declared = project.volume_defs()
        for (source, name) in project.volume_names().items():
            definition = declared.get(source)
            if isinstance(definition, dict) and definition.get("external"):
                continue
            resource = "Volume " + name
            if progress is not None:
                progress.event(resource, "Removing")
            (result, output) = _udocker(["volume", "rm", "-f", name])
            if result != 0:
                if progress is not None:
                    progress.event(resource, "Error", "error",
                                   "cannot remove volume")
                _warn("cannot remove volume: %s" % name)
                continue
            if progress is not None:
                progress.event(resource, "Removed", "done")
    return status


def _cmd_create(cli, options, rest):
    """compose create: create the service containers without starting them"""
    project = _load_project(options)
    _check_external_volumes(project)
    scales = _scale_map(_option_list(options, "--scale"))
    _check_scale(project, scales)
    progress = _progress(options, True)
    progress.start("create")
    order = _selected_order(project, project.select(rest),
                            options.get("--no-deps"))
    if not _prepare_images(project, order, options, progress):
        progress.done(False)
        return cli.STATUS_ERROR
    index = container_index(list_containers())
    if options.get("--remove-orphans"):
        _remove_orphans(project, index)
        index = container_index(list_containers())
    for service in order:
        count = _replicas(project, service, scales)
        (ok, dummy) = _start_service(project, service, count, options, index,
                                     create_only=True, progress=progress)
        if not ok:
            progress.done(False)
            return cli.STATUS_ERROR
    progress.done(True)
    return cli.STATUS_OK


def _cmd_scale(cli, options, rest):
    """compose scale: set the number of containers of the services"""
    project = _load_project(options)
    if not rest:
        raise ComposeError("scale requires at least one SERVICE=NUM argument")
    scales = _scale_map(rest)
    _check_scale(project, scales)
    _check_external_volumes(project)
    progress = _progress(options, True)
    progress.start("scale")
    order = _selected_order(project, list(scales), options.get("--no-deps"))
    index = container_index(list_containers())
    for service in order:
        count = _replicas(project, service, scales)
        (ok, dummy) = _start_service(project, service, count, options, index,
                                     progress=progress)
        if not ok:
            progress.done(False)
            return cli.STATUS_ERROR
    progress.done(True)
    return cli.STATUS_OK


def _ps_filters(options, record):
    """Apply the --filter and --status conditions to a container record"""
    status = _record_status(record)
    wanted = []
    for item in _option_list(options, "--status"):
        wanted.extend(part.strip() for part in str(item).split(",")
                      if part.strip())
    for item in _option_list(options, "--filter"):
        text = str(item)
        if text.startswith("status="):
            wanted.append(text[len("status="):])
    if wanted and status not in [item.lower() for item in wanted]:
        return False
    return True


def _cmd_ps(cli, options, rest):
    """compose ps: list the containers of the project"""
    project = _load_project(options)
    selected = project.select(rest)
    include_orphans = bool(options.get("--orphans"))
    rows = []
    index = container_index(list_containers())
    for name in sorted(index):
        service = _service_of_name(project, name, index[name])
        if not service:
            continue
        if service not in project.services:
            if not include_orphans:
                continue
        elif rest and service not in selected:
            continue
        record = index[name]
        if not options.get("--all") and not _record_running(record):
            continue
        if not _ps_filters(options, record):
            continue
        rows.append({
            "ID": name,
            "Name": name,
            "Service": service,
            "State": _record_status(record),
            "Status": str(record_field(record, "status")),
            "Image": str(record_field(record, "image")),
        })
    if options.get("--services"):
        printed = []
        for row in rows:
            if row["Service"] not in printed:
                printed.append(row["Service"])
                Msg().out(row["Service"])
        return cli.STATUS_OK
    if not rows:
        Msg().out("Info: no containers for project %s" % project.name,
                  l=Msg.INF)
        return cli.STATUS_OK
    if options.get("--quiet"):
        for row in rows:
            Msg().out(row["ID"])
        return cli.STATUS_OK
    text = _format_rows(options, rows, ["NAME", "SERVICE", "STATUS", "IMAGE"],
                        ["Name", "Service", "Status", "Image"],
                        [32, 16, 12, 0], options.get("--no-trunc"))
    if text:
        Msg().out(text)
    return cli.STATUS_OK


def _format_rows(options, rows, headers, fields, widths, no_trunc=False):
    """Render rows as a table, JSON or with a docker --format template"""
    fmt = _option_text(options, "--format")
    if fmt and fmt != "table":
        if fmt.startswith("json"):
            Msg().out(json.dumps(rows, indent=2))
            return ""
        if fmt.startswith("table "):
            Msg().out(render_table(fmt, rows))
            return ""
        Msg().out("\n".join(render_template(fmt, row) for row in rows))
        return ""
    cells = []
    for (header, width) in zip(headers, widths):
        cells.append(header if not width else "%-*.*s" % (width, width,
                                                          header))
    lines = [" ".join(cells).rstrip()]
    for row in rows:
        cells = []
        for (field, width) in zip(fields, widths):
            value = str(row.get(field, ""))
            if width and not no_trunc:
                value = value[:width]
            cells.append(value if not width else "%-*s" % (width, value))
        lines.append(" ".join(cells).rstrip())
    return "\n".join(lines)


def _log_options(options):
    """The udocker logs options for the time filtering flags"""
    extra = []
    since = _option_text(options, "--since")
    until = _option_text(options, "--until")
    if since:
        extra.append("--since=" + since)
    if until:
        extra.append("--until=" + until)
    if options.get("--timestamps"):
        extra.append("--timestamps")
    return extra


def _cmd_logs(cli, options, rest):
    """compose logs: print or follow the logs of the project containers"""
    project = _load_project(options)
    tail = _option_text(options, "--tail")
    if tail is not None and not str(tail).isdigit():
        raise ComposeError("invalid --tail value: %s" % tail)
    index = container_index(list_containers())
    number = _option_index(options)
    names = []
    for service in project.select(rest):
        if number is None:
            names.extend(_service_containers(project, service, index))
        else:
            names.append(_instance_name(project, service, number))
    extra = _log_options(options)
    prefixes = LogPrefixes(enabled=not options.get("--no-log-prefix"),
                           color=_ansi_enabled(options))
    if options.get("--follow"):
        stream_logs(names, tail, extra, prefixes)
        return cli.STATUS_OK
    for name in names:
        (status, output) = _udocker(["logs"] + _tail_options(tail) + extra +
                                    [name])
        if status != 0:
            return cli.STATUS_ERROR
        text = output.rstrip("\n")
        if not text:
            continue
        for line in text.split("\n"):
            Msg().out(prefixes.prefix(name) + line)
    return cli.STATUS_OK


def _yaml_scalar(value):
    """One YAML scalar; JSON quoting is valid YAML and keeps types intact"""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if text == "":
        return '""'
    if text != text.strip() or text.startswith("- ") or \
            re.search(r":\s|\s#|[\n\t\x00-\x1f\x7f]", text) or \
            text[:1] in "[]{}&*!|>'\"%@`,#?" or \
            text.lower() in ("true", "false", "null", "yes", "no", "on",
                             "off", "~") or \
            re.match(r"^[-+]?[0-9]*\.?[0-9]+([eE][-+]?[0-9]+)?$"
                     r"|^[-+]?\.(inf|nan)$", text, re.I):
        return json.dumps(text)
    return text


def _yaml_block(text):
    """Indicator and lines of a multi-line string as a block scalar"""
    trailing = len(text) - len(text.rstrip("\n"))
    if trailing > 1:
        return ("|+", text.rstrip("\n").split("\n") + [""] * (trailing - 1))
    if trailing == 1:
        return ("|", text[:-1].split("\n"))
    return ("|-", text.split("\n"))


def _yaml_flow(value):
    """A nested value rendered in flow style (JSON is valid YAML)"""
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    return _yaml_scalar(value)


def _yaml_lines(value, indent=0):
    """Recursive list of YAML lines of a value"""
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return [pad + "{}"]
        lines = []
        for (key, item) in value.items():
            if isinstance(item, (dict, list)) and item:
                lines.append(pad + str(key) + ":")
                lines.extend(_yaml_lines(item, indent + 1))
            elif isinstance(item, str) and "\n" in item:
                (indicator, block) = _yaml_block(item)
                lines.append(pad + str(key) + ": " + indicator)
                lines.extend(pad + "  " + line if line else ""
                             for line in block)
            else:
                lines.append(pad + str(key) + ": " + _yaml_flow(item))
        return lines
    if isinstance(value, list):
        if not value:
            return [pad + "[]"]
        lines = []
        for item in value:
            if isinstance(item, (dict, list)) and item:
                nested = _yaml_lines(item, indent + 1)
                lines.append(pad + "- " + nested[0].strip())
                lines.extend(nested[1:])
            elif isinstance(item, str) and "\n" in item:
                (indicator, block) = _yaml_block(item)
                lines.append(pad + "- " + indicator)
                lines.extend(pad + "  " + line if line else ""
                             for line in block)
            else:
                lines.append(pad + "- " + _yaml_flow(item))
        return lines
    return [pad + _yaml_flow(value)]


def dump_yaml(value):
    """Render a mapping as YAML, the default docker compose config format"""
    return "\n".join(_yaml_lines(value))


def _plan_hash(plan):
    """A stable hash of a normalized service like docker compose --hash"""
    payload = json.dumps(plan, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _network_names(project):
    """Network names declared by the services and the top level"""
    names = []

    def add(value):
        """Add the keys of a networks declaration"""
        if isinstance(value, dict):
            items = value.keys()
        elif isinstance(value, list):
            items = value
        else:
            return
        for item in items:
            if str(item) not in names:
                names.append(str(item))

    for config in project.all_services().values():
        if isinstance(config, dict):
            add(config.get("networks"))
    add(project.file.raw.get("networks"))
    return names


def _emit(options, text):
    """Write command output to stdout or to config --output"""
    path = _option_text(options, "--output")
    if not path:
        if text:
            Msg().out(text)
        return
    try:
        with open(path, "w") as filep:
            filep.write(text + "\n")
    except (IOError, OSError) as error:
        raise ComposeError("cannot write %s: %s" % (path, error))


CONFIG_SERVICE_KEYS = (
    "container_name", "deploy", "develop", "restart", "cap_drop",
    "cpu_period", "cpu_quota", "cpus", "cpu_shares", "command", "entrypoint",
    "environment", "extra_hosts", "hostname", "image", "ipc", "labels",
    "mem_limit", "network_mode", "networks", "pid", "pids_limit", "read_only",
    "runtime", "security_opt", "shm_size", "stop_grace_period",
    "stop_signal", "tmpfs", "ulimits", "user", "uts", "volumes",
    "working_dir", "build", "depends_on", "healthcheck", "ports")

SIZE_UNITS = {"b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3,
              "t": 1024 ** 4}
SIZE_PATTERN = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([bkmgt]?)"
                          r"(?:i?b)?\s*$")


def _config_size(text):
    """Bytes of a docker size string (64m -> "67108864")"""
    match = SIZE_PATTERN.match(str(text).lower())
    if not match:
        return str(text)
    value = float(match.group(1)) * SIZE_UNITS.get(match.group(2) or "b", 1)
    return str(int(value))


def parse_shm_size(value):
    """Normalize compose shm_size to a bytes string, raise when invalid"""
    if value in (None, ""):
        return ""
    text = _config_size(value)
    if not text.isdigit():
        raise ComposeError("invalid shm_size: %s" % value)
    return text


def _config_map(values):
    """key=value strings to the docker config mapping form"""
    result = OrderedDict()
    for item in values:
        (key, separator, value) = str(item).partition("=")
        if key:
            result[key] = value if separator else ""
    return result


def _config_extra_hosts(values):
    """host:address entries to the docker host=address form"""
    result = []
    for item in values:
        (host, separator, address) = str(item).rpartition(":")
        result.append("%s=%s" % (host, address) if separator else str(item))
    return result


def _config_ulimits(values):
    """name=soft[:hard] to an int or a soft/hard mapping"""
    result = OrderedDict()
    for item in values:
        (name, separator, value) = str(item).partition("=")
        if not separator or not name:
            continue
        (soft, colon, hard) = value.partition(":")
        try:
            result[name] = OrderedDict([("soft", int(soft)),
                                        ("hard", int(hard))]) \
                if colon else int(soft)
        except ValueError:
            continue
    return result


def _config_healthcheck(health):
    """docker healthcheck mapping, durations as Go duration strings"""
    if not health or not health.get("test"):
        return None
    model = OrderedDict([("test", list(health["test"]))])
    for key in ("timeout", "interval"):
        seconds = health.get(key)
        if seconds:
            model[key] = "%ds" % int(seconds)
    if health.get("retries"):
        model["retries"] = int(health["retries"])
    seconds = health.get("start_period")
    if seconds:
        model["start_period"] = "%ds" % int(seconds)
    return model


def _config_develop(rules):
    """docker develop.watch model"""
    if not rules:
        return None
    watch = []
    for rule in rules:
        entry = OrderedDict([("path", rule["path"]),
                             ("action", rule["action"])])
        if rule["target"] and rule["target"] != "/":
            entry["target"] = rule["target"]
        if rule["ignore"]:
            entry["ignore"] = list(rule["ignore"])
        if not rule["initial_sync"]:
            entry["initial_sync"] = False
        watch.append(entry)
    return OrderedDict([("watch", watch)])


def _config_depends_on(plan):
    """docker depends_on mapping with conditions"""
    result = OrderedDict()
    conditions = plan.get("depends_conditions") or {}
    for name in plan.get("depends_on") or []:
        result[name] = OrderedDict([
            ("condition", conditions.get(name) or "service_started"),
            ("required", True)])
    return result or None


def _config_ports(values):
    """docker config port objects"""
    result = []
    for spec in values:
        parsed = parse_port_spec(spec)
        if not parsed:
            continue
        (address, published, target, protocol) = parsed
        entry = OrderedDict([("mode", "ingress")])
        if address:
            entry["host_ip"] = address
        entry["target"] = int(target)
        if published:
            entry["published"] = published
        entry["protocol"] = protocol
        result.append(entry)
    return result or None


def _config_volume_entry(project, spec, defs, raw_item):
    """One docker config volume entry; raw_item is the long-syntax mapping"""
    volume = Uvolume(spec)
    (source, target) = volume.split()
    entry = OrderedDict()
    if volume.anonymous:
        entry["type"] = "volume"
        entry["target"] = target
    elif source.startswith(("/", ".", "~")):
        entry["type"] = "bind"
        entry["source"] = source
        entry["target"] = target
    else:
        entry["type"] = "volume"
        entry["source"] = _volume_key(project, source, defs)
        entry["target"] = target
    if volume.readonly:
        entry["read_only"] = True
    kind = "bind" if entry["type"] == "bind" else "volume"
    if isinstance(raw_item, dict):
        if isinstance(raw_item.get(kind), dict):
            entry[kind] = raw_item[kind]
    else:
        entry[kind] = OrderedDict()
    return entry


def _config_volumes(project, plan, raw=None):
    """docker config volume entries: bind, named and anonymous

    Short syntax always prints an empty bind/volume mapping, a long-syntax
    entry prints it only when the file declares options, like docker.
    """
    defs = project.file.volume_defs()
    entries = raw.get("volumes") if isinstance(raw, dict) else None
    entries = entries if isinstance(entries, list) else []
    specs = list(plan["volumes"])
    result = []
    position = 0
    for item in entries:
        if isinstance(item, dict):
            if str(item.get("type") or "volume") == "tmpfs":
                continue                  # not supported, warned at parse
        else:
            text = os.path.expanduser(str(item))
            if ":" not in text and not Uvolume(text).anonymous:
                continue                  # dropped by parse_volumes
        if position >= len(specs):
            break
        spec = specs[position]
        position += 1
        result.append(_config_volume_entry(project, spec, defs, item))
    while position < len(specs):
        result.append(_config_volume_entry(project, specs[position], defs,
                                           None))
        position += 1
    return result or None


def _volume_key(project, source, defs):
    """Declared name of a resolved named volume, the source when unknown"""
    for key in defs:
        if volume_name(project.name, key, defs) == source:
            return key
    return source


def config_service(project, service, plan):
    """One service in docker's normalized config model"""
    raw = project.file.services().get(service)
    raw = raw if isinstance(raw, dict) else {}
    model = OrderedDict()
    values = {
        "container_name": str(raw.get("container_name") or ""),
        "develop": _config_develop(plan["develop"]),
        "restart": plan["restart"],
        "cap_drop": plan["cap_drop"],
        "cpu_period": plan["cpu_period"],
        "cpu_quota": plan["cpu_quota"],
        "cpus": plan["cpus"],
        "cpu_shares": plan["cpu_shares"],
        "command": plan["command"],
        "entrypoint": plan["entrypoint"],
        "environment": _config_map(plan["environment"]),
        "extra_hosts": _config_extra_hosts(plan["extra_hosts"]),
        "hostname": plan["hostname"],
        "image": plan["image"] if raw.get("image") else "",
        "ipc": plan["ipc"],
        "labels": _config_map(plan["labels"]),
        "mem_limit": _config_size(plan["mem_limit"]) if plan["mem_limit"]
        else "",
        "network_mode": plan["network_mode"],
        "pid": plan["pid"],
        "pids_limit": plan["pids_limit"],
        "runtime": plan["runtime"],
        "security_opt": plan["security_opt"],
        "stop_grace_period": "%ds" % int(plan["stop_timeout"])
        if plan["stop_timeout"] else "",
        "stop_signal": plan["stop_signal"],
        "tmpfs": plan["tmpfs"],
        "shm_size": plan["shm_size"],
        "ulimits": _config_ulimits(plan["ulimits"]),
        "user": plan["user"],
        "uts": plan["uts"],
        "working_dir": plan["working_dir"],
        "build": plan["build"],
        "depends_on": _config_depends_on(plan),
        "healthcheck": _config_healthcheck(plan["healthcheck"]),
        "ports": _config_ports(plan["ports"]),
    }
    values["deploy"] = OrderedDict([("replicas", plan["replicas"])]) \
        if plan["replicas"] > 1 else None
    if plan["read_only"]:
        values["read_only"] = True
    elif "read_only" in raw:
        values["read_only"] = False
    if plan["network_mode"]:
        values["networks"] = None
    else:
        names = plan["networks"] or ["default"]
        values["networks"] = OrderedDict(
            (name, None) for name in sorted(names))
    values["volumes"] = _config_volumes(project, plan, raw)
    values["build"] = (OrderedDict([("context", plan["build"]),
                                    ("dockerfile", "Dockerfile")])
                       if plan["build"] else None)
    for key in CONFIG_SERVICE_KEYS:
        item = values.get(key)
        if item is None or item == "" or item == [] or item == {}:
            continue
        if key == "networks":
            model[key] = item
        elif key in ("environment", "labels", "ulimits"):
            if item:
                model[key] = item
        else:
            model[key] = item
    return model


def _config_top_networks(project, services):
    """Top level networks section of the normalized model"""
    declared = project.file.raw.get("networks")
    declared = declared if isinstance(declared, dict) else {}
    used = []
    for service in services:
        for name in services[service].get("networks") or []:
            if name not in used:
                used.append(name)
    if not used:
        return None
    result = OrderedDict()
    for name in sorted(used):
        definition = declared.get(name)
        definition = definition if isinstance(definition, dict) else {}
        explicit = definition.get("name")
        if explicit:
            resolved = str(explicit)
        elif definition.get("external"):
            resolved = name
        else:
            resolved = "%s_%s" % (project.name, name)
        result[name] = OrderedDict([("name", resolved)])
    return result


def _config_top_volumes(project, services):
    """Top level volumes section, only the ones a service references"""
    defs = project.file.volume_defs()
    used = []
    for service in services:
        for entry in services[service].get("volumes") or []:
            source = entry.get("source")
            if entry.get("type") == "volume" and source and \
                    source not in used:
                used.append(source)
    if not used:
        return None
    result = OrderedDict()
    for key in sorted(used):
        remaining = [name for name in defs if name == key]
        if not remaining:
            continue
        definition = defs.get(key)
        definition = definition if isinstance(definition, dict) else {}
        entry = OrderedDict([("name", volume_name(project.name, key, defs))])
        if definition.get("external"):
            entry["external"] = True
        result[key] = entry
    return result


def config_model(project, services):
    """The normalized project in docker's config model shape"""
    model = OrderedDict([("name", project.name)])
    model["services"] = OrderedDict(
        (service, config_service(project, service, project.plan(service)))
        for service in sorted(services))
    networks = _config_top_networks(project, model["services"])
    volumes = _config_top_volumes(project, model["services"])
    if networks:
        model["networks"] = networks
    if volumes:
        model["volumes"] = volumes
    for (key, value) in project.file.raw.items():
        if str(key).startswith("x-"):
            model[key] = _sorted_value(value)
    return model


def _sorted_value(value):
    """Mapping keys sorted like the docker compose YAML writer"""
    if isinstance(value, dict):
        return OrderedDict((key, _sorted_value(value[key]))
                           for key in sorted(value, key=str))
    if isinstance(value, list):
        return [_sorted_value(item) for item in value]
    return value


def _escape_dollars(value):
    """compose config prints a literal dollar as $$ like docker compose"""
    if isinstance(value, dict):
        return OrderedDict((key, _escape_dollars(item))
                           for (key, item) in value.items())
    if isinstance(value, list):
        return [_escape_dollars(item) for item in value]
    if isinstance(value, str):
        return value.replace("$", "$$")
    return value


def _cmd_config(cli, options, rest):
    """compose config: validate and print the normalized project"""
    project = _load_project(options)
    services = project.select(rest)
    fmt = _option_text(options, "--format", "yaml")
    if options.get("--quiet"):
        return cli.STATUS_OK
    if options.get("--services"):
        _emit(options, "\n".join(services))
        return cli.STATUS_OK
    if options.get("--volumes"):
        _emit(options, "\n".join(project.volume_names().values()))
        return cli.STATUS_OK
    if options.get("--images"):
        _emit(options, "\n".join(project.plan(service)["image"]
                                 for service in services))
        return cli.STATUS_OK
    if options.get("--profiles"):
        _emit(options, "\n".join(project.profiles()))
        return cli.STATUS_OK
    if options.get("--networks"):
        _emit(options, "\n".join(_network_names(project)))
        return cli.STATUS_OK
    if options.get("--environment"):
        values = dict(os.environ)
        values["COMPOSE_PROJECT_NAME"] = project.name
        _emit(options, "\n".join("%s=%s" % (key, values[key])
                                 for key in sorted(values)))
        return cli.STATUS_OK
    if options.get("--hash"):
        selector = _option_text(options, "--hash")
        wanted = services
        if selector and selector != "*":
            wanted = [item for item in selector.split(",") if item]
            unknown = [item for item in wanted if item not in project.services]
            if unknown:
                raise ComposeError("no such service: %s" % unknown[0])
        _emit(options, "\n".join("%s %s" % (service,
                                            _plan_hash(project.plan(service)))
                                 for service in wanted))
        return cli.STATUS_OK
    if fmt not in ("yaml", "json"):
        raise ComposeError("unsupported --format value: %s (use yaml or json)"
                           % fmt)
    model = config_model(project, services)
    if project.interpolate:
        model = _escape_dollars(model)
    if fmt == "json":
        text = json.dumps(model, indent=2)
    else:
        text = dump_yaml(model)
    _emit(options, text)
    return cli.STATUS_OK


def _cmd_build(cli, options, rest):
    """compose build: build the images of the services"""
    project = _load_project(options)
    selected = project.select(rest)
    if options.get("--with-dependencies"):
        services = project.order(selected)
    else:
        services = selected
    progress = _progress(options, True)
    progress.start("build")
    if not _build_services(project, services, options, progress):
        progress.done(False)
        return cli.STATUS_ERROR
    progress.done(True)
    return cli.STATUS_OK


def _cmd_pull(cli, options, rest):
    """compose pull: pull the images of the services"""
    project = _load_project(options)
    selected = project.select(rest)
    if options.get("--include-deps"):
        services = project.order(selected)
    else:
        services = selected
    progress = _progress(options, True)
    progress.start("pull")
    if not _pull_services(project, services, options, progress):
        progress.done(False)
        return cli.STATUS_ERROR
    progress.done(True)
    return cli.STATUS_OK


def _cmd_push(cli, options, rest):
    """compose push: push the images of the services"""
    project = _load_project(options)
    selected = project.select(rest)
    if options.get("--include-deps"):
        services = project.order(selected)
    else:
        services = selected
    ignore = bool(options.get("--ignore-missing"))
    for service in services:
        image = project.plan(service)["image"]
        if ignore and not _image_present(image):
            _warn("image is not available locally: %s" % image)
            continue
        Msg().out("Info: pushing image: %s" % image, l=Msg.INF)
        (status, dummy) = _udocker(["push", image])
        if status != 0:
            Msg().err("Error: cannot push image:", image)
            return cli.STATUS_ERROR
    return cli.STATUS_OK


def _service_names(project, rest, index=None):
    """Ordered mapping of existing container name to its service"""
    if index is None:
        index = container_index(list_containers())
    result = OrderedDict()
    for service in project.select(rest):
        for name in _existing_names(project, service, index):
            result[name] = service
    return result


def _cmd_start(cli, options, rest):
    """compose start: start the existing service containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    names = _service_names(project, rest, index)
    progress = _progress(options, True)
    progress.start("start")
    status = cli.STATUS_OK
    for name in names:
        record = index.get(name)
        if record is None or _record_running(record):
            continue
        resource = "Container " + name
        progress.event(resource, "Starting")
        (result, output) = _udocker(["start", name])
        if result != 0:
            progress.event(resource, "Error", "error", "cannot start container")
            status = cli.STATUS_ERROR
            continue
        progress.event(resource, "Started", "done")
    if options.get("--wait"):
        wanted = OrderedDict()
        for (name, service) in names.items():
            wanted.setdefault(service, []).append(name)
        timeout = _option_int(options, "--wait-timeout", 0)
        if not _wait_services(project, list(wanted), timeout, wanted, progress):
            progress.done(False)
            return cli.STATUS_ERROR
    progress.done(status == cli.STATUS_OK)
    return status


def _cmd_stop(cli, options, rest):
    """compose stop: stop the running service containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    names = _service_names(project, rest, index)
    timeout = _option_int(options, "--timeout")
    progress = _progress(options, True)
    progress.start("stop")
    status = cli.STATUS_OK
    for name in names:
        record = index.get(name)
        if record is None or not _record_running(record):
            continue
        resource = "Container " + name
        progress.event(resource, "Stopping")
        (result, output) = _udocker(["stop"] + _timeout_option(timeout) +
                                    [name])
        if result != 0:
            progress.event(resource, "Error", "error", "cannot stop container")
            status = cli.STATUS_ERROR
            continue
        progress.event(resource, "Stopped", "done")
    progress.done(status == cli.STATUS_OK)
    return status


def _cmd_restart(cli, options, rest):
    """compose restart: restart the service containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    names = _service_names(project, rest, index)
    timeout = _option_int(options, "--timeout")
    progress = _progress(options, True)
    progress.start("restart")
    status = cli.STATUS_OK
    for name in names:
        if name not in index:
            continue
        resource = "Container " + name
        progress.event(resource, "Restarting")
        (result, output) = _udocker(["restart"] + _timeout_option(timeout) +
                                    [name])
        if result != 0:
            progress.event(resource, "Error", "error",
                           "cannot restart container")
            status = cli.STATUS_ERROR
            continue
        progress.event(resource, "Started", "done")
    progress.done(status == cli.STATUS_OK)
    return status


def _cmd_kill(cli, options, rest):
    """compose kill: send a signal to the service containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    names = list(_service_names(project, rest, index))
    if options.get("--remove-orphans"):
        names.extend(orphan_names(project, index))
    signal = _option_text(options, "--signal", "SIGKILL")
    progress = _progress(options, True)
    progress.start("kill")
    status = cli.STATUS_OK
    for name in names:
        if name not in index:
            continue
        resource = "Container " + name
        progress.event(resource, "Killing")
        (result, output) = _udocker(["kill", "--signal=" + signal, name])
        if result != 0:
            progress.event(resource, "Error", "error", "cannot kill container")
            status = cli.STATUS_ERROR
            continue
        progress.event(resource, "Killed", "done")
    progress.done(status == cli.STATUS_OK)
    return status


def _cmd_pause(cli, options, rest):
    """compose pause: pause the service containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    status = cli.STATUS_OK
    for name in _service_names(project, rest, index):
        record = index.get(name)
        if record is None or not _record_running(record):
            continue
        (result, dummy) = _udocker(["pause", name])
        if result != 0:
            status = cli.STATUS_ERROR
    return status


def _cmd_unpause(cli, options, rest):
    """compose unpause: resume the paused service containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    status = cli.STATUS_OK
    for name in _service_names(project, rest, index):
        if name not in index:
            continue
        (result, dummy) = _udocker(["unpause", name])
        if result != 0:
            status = cli.STATUS_ERROR
    return status


def _cmd_rm(cli, options, rest):
    """compose rm: remove the service containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    progress = _progress(options, True)
    progress.start("rm")
    status = cli.STATUS_OK
    for name in _service_names(project, rest, index):
        if name not in index:
            continue
        resource = "Container " + name
        if options.get("--stop"):
            progress.event(resource, "Stopping")
            _udocker(["stop", name])
            progress.event(resource, "Stopped", "done")
        progress.event(resource, "Removing")
        (result, output) = _udocker(["rm", "-f", name])
        if result != 0:
            progress.event(resource, "Error", "error",
                           "cannot remove container")
            Msg().err("Error: cannot remove container:", name)
            status = cli.STATUS_ERROR
            continue
        progress.event(resource, "Removed", "done")
    progress.done(status == cli.STATUS_OK)
    return status


def _service_from_argument(project, text, options):
    """Replace a service:path argument with container:path"""
    if ":" not in text:
        return text
    (head, tail) = text.split(":", 1)
    if not head or os.path.isabs(text) or "/" in head:
        return text
    if head not in project.services:
        raise ComposeError("no such service: %s" % head)
    name = _instance_name(project, head, _option_index(options, 1))
    return name + ":" + tail


def _cmd_cp(cli, options, rest):
    """compose cp: copy files between a service container and the host"""
    if len(rest) != 2:
        raise ComposeError("cp requires a service:path and a destination")
    project = _load_project(options)
    (source, target) = rest
    argv = ["cp", _service_from_argument(project, source, options),
            _service_from_argument(project, target, options)]
    (status, output) = _udocker(argv)
    if output:
        Msg().out(output.rstrip("\n"))
    return status


def _cmd_commit(cli, options, rest):
    """compose commit: create an image from a service container"""
    if not rest:
        raise ComposeError("commit requires a service name")
    project = _load_project(options)
    service = rest[0]
    plan = project.plan(service)
    image = rest[1] if len(rest) > 1 else plan["image"]
    argv = ["commit"]
    message = _option_text(options, "--message")
    author = _option_text(options, "--author")
    if message:
        argv.append("--message=" + message)
    if author:
        argv.append("--author=" + author)
    argv.extend([_instance_name(project, service, _option_index(options, 1)),
                 image])
    (status, output) = _udocker(argv)
    if output:
        Msg().out(output.rstrip("\n"))
    return status


def _cmd_export(cli, options, rest):
    """compose export: export a service container to a tar file"""
    if not rest:
        raise ComposeError("export requires a service name")
    project = _load_project(options)
    output = _option_text(options, "--output")
    if not output:
        raise ComposeError("export writes a tar stream to stdout in docker"
                           " compose; this implementation needs --output/-o")
    (status, message) = _udocker(["export", "-o", output,
                                  _instance_name(project, rest[0],
                                                 _option_index(options, 1))])
    if message:
        Msg().out(message.rstrip("\n"))
    return status


def _cmd_events(cli, options, rest):
    """compose events: stream the events of the project containers"""
    project = _load_project(options)
    argv = ["events"]
    since = _option_text(options, "--since")
    until = _option_text(options, "--until")
    if since:
        argv.append("--since=" + since)
    if until:
        argv.append("--until=" + until)
    if options.get("--json"):
        argv.append("--format=json")
    index = container_index(list_containers())
    names = []
    for service in project.select(rest):
        names.extend(_service_containers(project, service, index))
    if names:
        argv.append("--filter=container=" + ",".join(names))
    return _udocker(argv, stream=True)[0]


def _cmd_images(cli, options, rest):
    """compose images: list the images of the service containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    names = _service_names(project, rest, index)
    rows = []
    for name in names:
        record = index.get(name)
        if record is None:
            continue
        rows.append({"Container": name, "Name": name,
                     "Image": str(record_field(record, "image"))})
    if not rows:
        return cli.STATUS_OK
    if options.get("--quiet"):
        for row in rows:
            Msg().out(row["Container"])
        return cli.STATUS_OK
    text = _format_rows(options, rows, ["CONTAINER", "IMAGE"],
                        ["Container", "Image"], [32, 0])
    if text:
        Msg().out(text)
    return cli.STATUS_OK


def _project_of_container(name):
    """The compose project a container name belongs to"""
    parts = name.rsplit("_", 2)
    if len(parts) == 3 and parts[2].isdigit():
        return parts[0]
    return ""


def _ls_filters(options, project):
    """Apply ls --filter name=/status= conditions"""
    for item in _option_list(options, "--filter"):
        text = str(item)
        if "=" not in text:
            continue
        (key, value) = text.split("=", 1)
        if key == "name" and value not in project["Name"]:
            return False
        if key == "status" and value != project["State"]:
            return False
    return True


def _cmd_ls(cli, options, rest):
    """compose ls: list the compose projects found in the repository"""
    index = container_index(list_containers())
    projects = OrderedDict()
    for name in sorted(index):
        project = _project_of_container(name)
        if not project:
            continue
        entry = projects.setdefault(project, {"Name": project,
                                              "State": "exited"})
        if _record_running(index[name]):
            entry["State"] = "running"
    rows = []
    for entry in projects.values():
        if not options.get("--all") and entry["State"] != "running":
            continue
        if not _ls_filters(options, entry):
            continue
        rows.append(entry)
    if options.get("--quiet"):
        for row in rows:
            Msg().out(row["Name"])
        return cli.STATUS_OK
    if not rows:
        return cli.STATUS_OK
    text = _format_rows(options, rows, ["NAME", "STATUS"],
                        ["Name", "State"], [32, 0])
    if text:
        Msg().out(text)
    return cli.STATUS_OK


def _volume_exists(name):
    """True when the named volume exists in the udocker repository"""
    path = os.path.join(str(Config.conf["topdir"]), "volumes", name, "_data")
    return os.path.isdir(path)


def _cmd_volumes(cli, options, rest):
    """compose volumes: list the named volumes of the project"""
    project = _load_project(options)
    project.select(rest)
    rows = [{"Name": name} for name in project.volume_names().values()
            if _volume_exists(name)]
    if not rows:
        return cli.STATUS_OK
    if options.get("--quiet"):
        for row in rows:
            Msg().out(row["Name"])
        return cli.STATUS_OK
    text = _format_rows(options, rows, ["NAME"], ["Name"], [40])
    if text:
        Msg().out(text)
    return cli.STATUS_OK


def _cmd_top(cli, options, rest):
    """compose top: display the processes of the service containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    status = cli.STATUS_OK
    for name in _service_names(project, rest, index):
        if name not in index:
            continue
        (result, output) = _udocker(["top", name])
        if result != 0:
            status = cli.STATUS_ERROR
            continue
        if output:
            Msg().out(output.rstrip("\n"))
    return status


def _cmd_port(cli, options, rest):
    """compose port: print the public port of a service container"""
    if not rest:
        raise ComposeError("port requires a service name")
    project = _load_project(options)
    name = _instance_name(project, rest[0], _option_index(options, 1))
    mapping = rest[1] if len(rest) > 1 else ""
    protocol = _option_text(options, "--protocol")
    if mapping and protocol and "/" not in mapping:
        mapping = mapping + "/" + protocol
    (status, output) = _udocker(["port", name, mapping])
    if output:
        Msg().out(output.rstrip("\n"))
    return status


def _cmd_wait(cli, options, rest):
    """compose wait: wait until the service containers stop"""
    if not rest:
        raise ComposeError("wait requires at least one service name")
    project = _load_project(options)
    selected = project.select(rest)
    index = container_index(list_containers())
    status = cli.STATUS_OK
    for service in selected:
        for name in _service_containers(project, service, index):
            (result, output) = _udocker(["wait", name])
            if result != 0:
                status = cli.STATUS_ERROR
                continue
            if output.strip():
                Msg().out(output.strip())
    if options.get("--down-project"):
        progress = _progress(options, True)
        progress.start("down")
        _down_project(cli, project, options, selected,
                      container_index(list_containers()), progress)
        progress.done()
    return status


def _cmd_stats(cli, options, rest):
    """compose stats: print one resource usage snapshot of the containers"""
    project = _load_project(options)
    index = container_index(list_containers())
    names = []
    for name in _service_names(project, rest, index):
        record = index.get(name)
        if record is None:
            continue
        if not options.get("--all") and not _record_running(record):
            continue
        names.append(name)
    if not names:
        return cli.STATUS_OK
    fmt = _option_text(options, "--format")
    if fmt == "json":
        rows = [{"Name": name, "State": _record_status(index[name])}
                for name in names]
        Msg().out(json.dumps(rows, indent=2))
        return cli.STATUS_OK
    if fmt and fmt not in ("table",):
        raise ComposeError("stats --format supports table and json, not: %s"
                           % fmt)
    (status, output) = _udocker(["stats"] + names)
    if output:
        Msg().out(output.rstrip("\n"))
    return status


def _oneoff_arguments(plan, options, command):
    """The udocker run command line of a one-off service container"""
    args = ["run"]
    if options.get("--rm"):
        args.append("--rm")
    if options.get("--detach"):
        args.append("-d")
    if options.get("--interactive"):
        args.append("-i")
    if not options.get("--no-tty") and sys.stdout.isatty() and \
            not options.get("--detach"):
        args.append("-t")
    environment = list(plan["environment"])
    for item in _option_list(options, "--env"):
        if "=" in item:
            environment.append(item)
    for item in environment:
        args.append("--env=" + item)
    for item in _option_list(options, "--env-from-file"):
        args.append("--env-file=" + item)
    for item in plan["volumes"] + _option_list(options, "--volume"):
        args.append("--volume=" + item)
    for item in plan.get("tmpfs") or []:
        args.append("--tmpfs=" + item)
    if plan.get("shm_size"):
        args.append("--shm-size=" + plan["shm_size"])
    if plan.get("mem_limit"):
        args.append("--memory=" + plan["mem_limit"])
    if plan.get("pids_limit") is not None:
        args.append("--pids-limit=%s" % plan["pids_limit"])
    if plan.get("cpus") is not None:
        args.append("--cpus=%s" % plan["cpus"])
    if plan.get("cpu_shares") is not None:
        args.append("--cpu-shares=%s" % plan["cpu_shares"])
    if plan.get("read_only"):
        args.append("--read-only")
    for item in plan.get("cap_drop") or []:
        args.append("--cap-drop=" + item)
    for item in plan.get("security_opt") or []:
        args.append("--security-opt=" + item)
    if plan.get("uts"):
        args.append("--uts=" + plan["uts"])
    if plan.get("ipc"):
        args.append("--ipc=" + plan["ipc"])
    if plan.get("pid"):
        args.append("--pid=" + plan["pid"])
    if plan.get("runtime"):
        args.append("--runtime=" + plan["runtime"])
    if plan.get("cpu_period") is not None:
        args.append("--cpu-period=%s" % plan["cpu_period"])
    if plan.get("cpu_quota") is not None:
        args.append("--cpu-quota=%s" % plan["cpu_quota"])
    if options.get("--service-ports"):
        for item in plan["ports"]:
            args.append("--publish=" + item)
    for item in _option_list(options, "--publish"):
        args.append("--publish=" + item)
    workdir = _option_text(options, "--workdir") or plan["working_dir"]
    if workdir:
        args.append("--workdir=" + workdir)
    user = _option_text(options, "--user") or plan["user"]
    if user:
        args.append("--user=" + user)
    entrypoint = _option_text(options, "--entrypoint")
    if entrypoint:
        args.append("--entrypoint=" + entrypoint)
    elif plan["entrypoint"]:
        args.append("--entrypoint=" + " ".join(plan["entrypoint"]))
    for item in plan["labels"] + _option_list(options, "--label"):
        args.append("--label=" + item)
    if plan["hostname"]:
        args.append("--hostname=" + plan["hostname"])
    for item in plan.get("extra_hosts") or []:
        args.append("--add-host=" + item)
    for item in plan.get("dns_hosts") or []:
        args.append("--add-host=" + item)
    for item in plan["ulimits"]:
        args.append("--ulimit=" + item)
    if plan["stop_signal"]:
        args.append("--stop-signal=" + plan["stop_signal"])
    pull = _option_text(options, "--pull")
    if pull:
        args.append("--pull=" + pull)
    name = _option_text(options, "--name")
    if name:
        args.append("--name=" + name)
        args.append("--add-host=%s:127.0.0.1" % name)
    args.append(plan["image"])
    args.extend(command or plan["command"])
    return args


def _udocker_detached(args):
    """Start a udocker child in the background without waiting for it"""
    argv = child_arguments(args)
    Msg().out("Debug: exec detached: %s" % " ".join(argv), l=Msg.DBG)
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except (OSError, ValueError) as error:
        Msg().err("Error: cannot start background command:", str(error))
        return 1
    Msg().out(str(proc.pid))
    return 0


def _cmd_run(cli, options, rest):
    """compose run: run a one-off command on a service"""
    if not rest:
        raise ComposeError("run requires a service name")
    project = _load_project(options)
    service = rest[0]
    command = rest[1:]
    plan = project.plan(service)
    progress = _progress(options, True)
    progress.start("run")
    if not _prepare_images(project, [service], options, progress):
        progress.done(False)
        return cli.STATUS_ERROR
    index = container_index(list_containers())
    if options.get("--remove-orphans"):
        _remove_orphans(project, index)
        index = container_index(list_containers())
    if not options.get("--no-deps"):
        for dependency in project.order([service])[:-1]:
            count = _replicas(project, dependency, {})
            (ok, dummy) = _start_service(project, dependency, count, options,
                                         index, progress=progress)
            if not ok:
                progress.done(False)
                return cli.STATUS_ERROR
    progress.done(True)
    if not _option_text(options, "--name"):
        options["--name"] = oneoff_name(project.name, service)
    args = _oneoff_arguments(plan, options, command)
    if options.get("--detach"):
        return _udocker_detached(args)
    return _udocker(args, stream=True)[0]


def _cmd_exec(cli, options, rest):
    """compose exec: execute a command in a running service container"""
    if len(rest) < 2:
        raise ComposeError("exec requires a service name and a command")
    project = _load_project(options)
    args = ["exec"]
    for item in _option_list(options, "--env"):
        args.append("--env=" + item)
    user = _option_text(options, "--user")
    if user:
        args.append("--user=" + user)
    workdir = _option_text(options, "--workdir")
    if workdir:
        args.append("--workdir=" + workdir)
    if not options.get("--no-tty") and not options.get("--detach") and \
            sys.stdout.isatty():
        args.append("-t")
    args.append(_instance_name(project, rest[0], _option_index(options, 1)))
    args.extend(rest[1:])
    if options.get("--detach"):
        return _udocker_detached(args)
    return _udocker(args, stream=True)[0]


def _cmd_version(cli, options, rest):
    """compose version: print the compose version like the real one"""
    fmt = _option_text(options, "--format")
    if options.get("--short"):
        Msg().out(COMPOSE_VERSION[1:])
        return cli.STATUS_OK
    if fmt in (None, "", "pretty"):
        Msg().out("Docker Compose version %s" % COMPOSE_VERSION)
        return cli.STATUS_OK
    if fmt == "json":
        Msg().out(json.dumps({"version": COMPOSE_VERSION}))
        return cli.STATUS_OK
    raise ComposeError("unsupported --format value: %s (use pretty or json)"
                       % fmt)


POSITIONAL_COMMAND_PAGES = ("exec", "run")


def _raw_arguments():
    """The compose arguments as typed after the compose word"""
    argv = list(sys.argv)
    try:
        index = argv.index("compose")
    except ValueError:
        return []
    return argv[index + 1:]


def _print_usage():
    """Print the compose subcommand list on stderr"""
    Msg().err("Commands: up, down, ps, logs, config")
    Msg().err("Also: attach, bridge, build, commit, cp, create, events, exec,"
              " export, images, kill, ls, pause, port, publish, pull, push,"
              " restart, rm, run, scale, start, stats, stop, top, unpause,"
              " version, volumes, wait, watch")
    Msg().err("See: udocker compose --help")


def _watch_stat(path):
    """Modification time and size of one file, None when it vanished"""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


def _watch_ignored(relative, patterns):
    """True when a watched relative path matches an ignore pattern"""
    for pattern in patterns:
        text = str(pattern).strip()
        if not text:
            continue
        if text.endswith("/"):
            if relative == text[:-1] or relative.startswith(text):
                return True
            continue
        if fnmatch.fnmatch(relative, text) or \
                fnmatch.fnmatch(os.path.basename(relative), text):
            return True
    return False


def _watch_files(rule):
    """Relative path of every watched file of one rule, in walk order"""
    files = OrderedDict()
    base = rule["path"]
    if os.path.isfile(base):
        files[""] = base
        return files
    if not os.path.isdir(base):
        return files
    for (directory, subdirs, names) in os.walk(base):
        relative_dir = os.path.relpath(directory, base)
        prefix = "" if relative_dir == "." else relative_dir + os.sep
        kept = []
        for item in sorted(subdirs):
            if not _watch_ignored(prefix + item, rule["ignore"]):
                kept.append(item)
        subdirs[:] = kept
        for name in sorted(names):
            relative = prefix + name
            if _watch_ignored(relative, rule["ignore"]):
                continue
            files[relative] = os.path.join(directory, name)
    return files


def _watch_changes(rule, snapshot):
    """(changed, removed, current) files of one rule since the snapshot"""
    current = OrderedDict()
    for (relative, path) in _watch_files(rule).items():
        stamp = _watch_stat(path)
        if stamp is not None:
            current[relative] = stamp
    changed = [relative for (relative, stamp) in current.items()
               if snapshot.get(relative) != stamp]
    removed = [relative for relative in snapshot if relative not in current]
    return (changed, removed, current)


def _container_root(name):
    """Host path of the root tree of a container, empty when absent"""
    topdir = str(Config.conf.get("topdir") or "")
    path = os.path.join(topdir, "containers", str(name), "ROOT")
    return os.path.realpath(path) if os.path.isdir(path) else ""


def _watch_target(root, target):
    """Host path of a watch target inside the container root"""
    path = os.path.normpath(os.path.join(root, str(target).lstrip("/")))
    if path != root and not path.startswith(root + os.sep):
        raise ComposeError("watch target escapes the container: %s" % target)
    return path


def _watch_remove(path):
    """Remove one synced file, link or directory"""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        elif os.path.lexists(path):
            os.remove(path)
    except OSError:
        pass


def _watch_sync(name, rule, changed, removed):
    """Copy the changed files of one rule into a running container"""
    root = _container_root(name)
    if not root:
        raise ComposeError("container %s has no root tree: create it first"
                           % name)
    destination = _watch_target(root, rule["target"])
    for relative in changed:
        if relative:
            source = os.path.join(rule["path"], relative)
        else:
            source = rule["path"]
        if not os.path.isfile(source):
            continue
        target = os.path.join(destination, relative) if relative else \
            destination
        if os.path.isdir(target):
            target = os.path.join(target, os.path.basename(source))
        parent = os.path.dirname(target)
        try:
            if parent:
                os.makedirs(parent, exist_ok=True)
            shutil.copy2(source, target)
        except OSError as error:
            raise ComposeError("cannot sync %s: %s" % (source, error))
    for relative in removed:
        target = os.path.join(destination, relative) if relative else \
            destination
        _watch_remove(target)


def _watch_rules(project, services):
    """(service, container name, rule) of the selected services"""
    rules = []
    for service in services:
        for rule in project.plan(service)["develop"]:
            rules.append((service, _instance_name(project, service), rule))
    return rules


def _watch_rebuild(project, service):
    """Rebuild the image of a service and recreate its container"""
    if not project.plan(service)["build"]:
        raise ComposeError("service %s has no build section to rebuild"
                           % service)
    if not _build_services(project, [service], {}):
        return False
    options = {"--force-recreate": True}
    index = container_index(list_containers())
    (ok, dummy) = _start_service(project, service, 1, options, index)
    return ok


def _watch_apply(project, service, name, rule, changed, removed, options):
    """Apply the action of one triggered watch rule"""
    action = rule["action"]
    if not options.get("--quiet"):
        Msg().out("Info: %s: %s (%d changed file(s))"
                  % (action, service, len(changed)), l=Msg.INF)
    if action.startswith("rebuild"):
        if not _watch_rebuild(project, service):
            raise ComposeError("rebuild failed for service: %s" % service)
    if "sync" in action:
        prune = removed if options.get("--prune") else []
        _watch_sync(name, rule, changed, prune)
    if action.endswith("+restart"):
        _udocker(["restart", name])
    return True


def _watch_loop(cli, project, rules, options):
    """Poll the watch rules and apply the matching action on change"""
    snapshots = []
    for (service, name, rule) in rules:
        (changed, dummy, snapshot) = _watch_changes(rule, {})
        if "sync" in rule["action"] and rule["initial_sync"]:
            _watch_sync(name, rule, changed, [])
        snapshots.append(snapshot)
    services = sorted(set(service for (service, dummy, dummy) in rules))
    Msg().out("Info: watching %s, Ctrl-C stops watching"
              % ", ".join(services), l=Msg.INF)
    try:
        while True:
            time.sleep(WATCH_INTERVAL)
            for (position, (service, name, rule)) in enumerate(rules):
                (changed, removed, current) = _watch_changes(
                    rule, snapshots[position])
                snapshots[position] = current
                if not changed and not (removed and
                                        options.get("--prune")):
                    continue
                _watch_apply(project, service, name, rule, changed, removed,
                             options)
    except KeyboardInterrupt:
        Msg().out("Info: stopped watching", l=Msg.INF)
    return cli.STATUS_OK


def _cmd_watch(cli, options, rest):
    """compose watch: sync source changes into the running services"""
    project = _load_project(options)
    selected = project.select(rest)
    rules = _watch_rules(project, selected)
    if not rules:
        raise ComposeError("no develop.watch rules for: %s"
                           % ", ".join(selected))
    if not options.get("--no-up"):
        status = _cmd_up(cli, options, rest)
        if status != cli.STATUS_OK:
            return status
    for (service, name, dummy) in rules:
        if not _container_root(name):
            raise ComposeError("container %s is not created: run compose up"
                               " first or drop --no-up" % name)
    return _watch_loop(cli, project, rules, options)


HANDLERS = {
    "build": _cmd_build,
    "commit": _cmd_commit,
    "config": _cmd_config,
    "cp": _cmd_cp,
    "create": _cmd_create,
    "down": _cmd_down,
    "events": _cmd_events,
    "exec": _cmd_exec,
    "export": _cmd_export,
    "images": _cmd_images,
    "kill": _cmd_kill,
    "logs": _cmd_logs,
    "ls": _cmd_ls,
    "pause": _cmd_pause,
    "port": _cmd_port,
    "ps": _cmd_ps,
    "pull": _cmd_pull,
    "push": _cmd_push,
    "restart": _cmd_restart,
    "rm": _cmd_rm,
    "run": _cmd_run,
    "scale": _cmd_scale,
    "stats": _cmd_stats,
    "start": _cmd_start,
    "stop": _cmd_stop,
    "top": _cmd_top,
    "unpause": _cmd_unpause,
    "up": _cmd_up,
    "version": _cmd_version,
    "volumes": _cmd_volumes,
    "wait": _cmd_wait,
    "watch": _cmd_watch,
}


def do_compose(cli, cmdp):
    """
    compose: run a multi-container project described by a compose file
    compose [globals] <command> [options] [services...]
    -f, --file=<file>          :compose file, repeatable (default: compose.yaml,
                                compose.yml, docker-compose.yml or .yaml;
                                $COMPOSE_FILE)
    -p, --project-name=<name>  :project name (default: name field or directory)
    --project-directory=<dir>  :base directory for relative paths
    --env-file=<file>          :environment file used for interpolation
    --profile=<name>           :enable the services of a profile, "*" for all
    --ansi=<mode>              :never, always or auto; colours of the log
                                prefixes and of the progress block
    --progress=<mode>          :auto, tty, plain, json or quiet; the docker
                                resource events of the build/run commands
    --parallel=<n>             :accepted, services start one at a time
    --compatibility            :accepted, no compose v1 compatibility mode
    --dry-run                  :print the command instead of running it

    Commands:
      up [options] [services...]   :create and start the services
      create [options] [services...]:create the containers, do not start them
      down [options] [services...]:stop and delete the project containers
      start|stop|restart|kill|pause|unpause|rm [services...]
      ps [options] [services...]   :list the project containers
      logs [options] [services...] :print or follow the service logs (-f is
                                    follow here, --file selects the file)
      config [options] [services...]:print the normalized project as YAML
                                    (--format json for JSON, --services,
                                    --volumes, --images, --hash, --profiles,
                                    --environment, -q, -o file)
      build|pull|push [services...]:build, pull or push the service images
      scale [--no-deps] SERVICE=NUM...:set the number of containers
      run [options] SERVICE [CMD]  :run a one-off command on a service
      exec [options] SERVICE CMD   :execute a command in a running container
      images|top|port|cp|commit|export|events|wait|stats|ls|volumes|version
      watch [--no-up] [--prune] [SERVICE...]: apply the develop.watch rules
                                    (sync, sync+restart, rebuild, rebuild+sync)
                                    until Ctrl-C
      attach, bridge and publish are not applicable to rootless udocker
      and fail with an explicit message.

    Containers are named <project>_<service>_<replica> and are started
    detached through the supervisor in any execution mode (P/F/S use the
    monitor process group, R uses runc). A service runs one container unless
    the file sets deploy.replicas or the command uses --scale/scale; the
    containers of a service share the host network stack, so a replica
    cannot reuse a fixed published host port. Every docker compose option is
    either implemented, accepted as a no-op, or rejected with an explicit
    root-only / not-applicable error; unknown options are usage errors.
    Differences: no container networks beyond the host network stack, so the
    progress block has no Network rows and services do not resolve by name;
    only tcp ports with a host port are published; pull and build events are
    reported per image, without the per-layer rows of a daemon. `watch` polls
    the source tree every second instead of using a filesystem notification
    (files removed locally are only pruned with --prune).
    """
    consume = getattr(cmdp, "consume_all", None)
    if consume is not None:
        consume()
    args = _raw_arguments()
    if not args:
        Msg().out(do_compose.__doc__)
        return cli.STATUS_OK
    if args[0] in ("-h", "--help", "help") or "-h" in args or \
            "--help" in args:
        Msg().out(do_compose.__doc__)
        return cli.STATUS_OK
    try:
        (global_options, rest) = parse_options(args, "", True)
        if not rest:
            Msg().err("Error: compose command expected")
            _print_usage()
            return cli.STATUS_ERROR
        page = rest[0]
        if page.startswith("-"):
            raise ComposeError("compose command expected, got: %s" % page)
        if page not in HANDLERS and page not in NOT_APPLICABLE_COMMANDS:
            Msg().err("Error: unknown compose command:", page)
            _print_usage()
            return cli.STATUS_ERROR
        (command_options, positional) = parse_options(
            rest[1:], page, page in POSITIONAL_COMMAND_PAGES)
        options = dict(global_options)
        options.update(command_options)
        if options.get("--dry-run"):
            Msg().out("Dry run: %s" % " ".join(["compose"] + rest))
            return cli.STATUS_OK
        if page in NOT_APPLICABLE_COMMANDS:
            raise ComposeError("%s is not applicable to rootless udocker: %s"
                               % (page, NOT_APPLICABLE_COMMANDS[page]))
        return HANDLERS[page](cli, options, positional)
    except ComposeError as error:
        Msg().err("Error:", str(error))
        return cli.STATUS_ERROR
    except (IOError, OSError) as error:
        Msg().err("Error:", str(error))
        return cli.STATUS_ERROR
    except KeyboardInterrupt:
        Msg().out("Info: keyboard interrupt", l=Msg.INF)
        kill_active()
        return cli.STATUS_OK

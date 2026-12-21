# -*- coding: utf-8 -*-
"""Docker --ulimit handling: parsing, OCI rlimits and process limits."""

import ctypes
import os

try:
    import resource
except ImportError:                     # pragma: no cover - non POSIX
    resource = None

NAMES = {
    "as": "AS", "core": "CORE", "cpu": "CPU", "data": "DATA",
    "fsize": "FSIZE", "locks": "LOCKS", "memlock": "MEMLOCK",
    "msgqueue": "MSGQUEUE", "nice": "NICE", "nofile": "NOFILE",
    "nproc": "NPROC", "rss": "RSS", "rtprio": "RTPRIO",
    "rttime": "RTTIME", "sigpending": "SIGPENDING", "stack": "STACK",
}

UNLIMITED = (1 << 64) - 1


def parse(statement):
    """Parse a name=soft[:hard] statement, raise ValueError when invalid"""
    text = str(statement).strip()
    (name, separator, value) = text.partition("=")
    name = name.strip().lower()
    if not separator:
        raise ValueError("expected name=soft[:hard]: %s" % text)
    if name not in NAMES:
        raise ValueError("unknown ulimit: %s" % name)
    value = value.strip()
    if not value:
        raise ValueError("missing value: %s" % text)
    parts = value.split(":")
    if len(parts) > 2:
        raise ValueError("invalid ulimit: %s" % text)
    try:
        soft = int(parts[0])
        hard = int(parts[1]) if len(parts) == 2 else soft
    except ValueError:
        raise ValueError("invalid number in ulimit: %s" % text)
    return {"name": name, "type": "RLIMIT_" + NAMES[name],
            "soft": soft, "hard": hard}


def parse_all(statements):
    """Parse every --ulimit statement, raise ValueError on the first bad one"""
    return [parse(item) for item in statements or []]


def parse_size(text):
    """Parse a docker memory size such as 512m or 1.5g into bytes"""
    value = str(text).strip().lower()
    units = {"b": 1, "k": 1024, "m": 1024 ** 2,
             "g": 1024 ** 3, "t": 1024 ** 4}
    unit = 1
    if value and value[-1] in units:
        unit = units[value[-1]]
        value = value[:-1]
    try:
        number = float(value)
    except ValueError:
        raise ValueError("invalid size: %s" % text)
    if number <= 0:
        raise ValueError("size must be positive: %s" % text)
    return int(number * unit)


def oci_rlimits(statements):
    """OCI process.rlimits entries used by the runc engine"""
    entries = []
    for item in parse_all(statements):
        entries.append({
            "type": item["type"],
            "soft": item["soft"] if item["soft"] >= 0 else UNLIMITED,
            "hard": item["hard"] if item["hard"] >= 0 else UNLIMITED,
        })
    return entries


def apply(statements):
    """Set process rlimits inherited by the P/F/S children.

    Returns the previous values so restore() can put them back.
    """
    saved = []
    for item in parse_all(statements):
        limit = _rlimit(item["name"])
        previous = resource.getrlimit(limit)
        soft = _value(item["soft"])
        hard = _value(item["hard"])
        if hard > previous[1]:
            restore(saved)
            raise ValueError("cannot raise the hard limit of %s without"
                             " CAP_SYS_RESOURCE" % item["name"])
        if soft > hard:
            restore(saved)
            raise ValueError("soft limit above hard limit for %s"
                             % item["name"])
        try:
            resource.setrlimit(limit, (soft, hard))
        except (ValueError, OSError) as error:
            restore(saved)
            raise ValueError("cannot set ulimit %s: %s"
                             % (item["name"], error))
        saved.append((limit, previous))
    return saved


def restore(saved):
    """Restore the process rlimits saved by apply()"""
    if not saved:
        return
    for (limit, previous) in reversed(saved):
        try:
            resource.setrlimit(limit, previous)
        except (ValueError, OSError):
            pass


def _unlimited(value):
    """Is this rlimit value RLIM_INFINITY (-1 on older Pythons)"""
    return value < 0 or value == getattr(resource, "RLIM_INFINITY", -1)


def hard_limit_error(statements):
    """Error text for a hard limit the rootless process cannot raise

    Raising a hard limit needs CAP_SYS_RESOURCE, which an unprivileged
    process (and a container in a user namespace) does not get, so such
    a --ulimit is refused before the container starts.
    """
    for item in parse_all(statements):
        current = resource.getrlimit(_rlimit(item["name"]))[1]
        requested = item["hard"]
        if _unlimited(current):
            continue                        # unlimited host hard limit
        if requested < 0 or requested > current:
            return ("--ulimit %s=%s:%s cannot be raised rootless: the host"
                    " hard limit of %s is %s"
                    % (item["name"], item["soft"], item["hard"],
                       item["name"], current))
    return ""


def _rlimit(name):
    """The resource module constant of an ulimit name"""
    if resource is None:
        raise ValueError("ulimits require a POSIX system")
    limit = getattr(resource, "RLIMIT_" + NAMES[name], None)
    if limit is None:
        raise ValueError("ulimit not supported here: %s" % name)
    return limit


def _value(number):
    """Soft/hard value with -1 meaning unlimited"""
    return resource.RLIM_INFINITY if number < 0 else number


class _RLimit(ctypes.Structure):
    """struct rlimit: the soft and hard value of one resource"""

    _fields_ = [("cur", ctypes.c_ulong), ("max", ctypes.c_ulong)]


def prlimit(pid, name, soft=None, hard=None):
    """Read or change the resource limits of a running process.

    Only the values given are changed; the previous (soft, hard) pair is
    returned.  Unprivileged callers can lower limits and raise them up to
    the existing hard limit, which is what `udocker update` relies on.
    """
    if resource is None:
        raise ValueError("ulimits require a POSIX system")
    limit = _rlimit(name)
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
    except OSError:                     # musl and other libc names
        libc = ctypes.CDLL(None, use_errno=True)
    call = getattr(libc, "prlimit", None)
    if call is None:
        raise ValueError("prlimit is not available on this system")
    call.argtypes = [ctypes.c_int, ctypes.c_int,
                     ctypes.POINTER(_RLimit), ctypes.POINTER(_RLimit)]
    call.restype = ctypes.c_int
    previous = _RLimit()
    if call(pid, limit, None, ctypes.byref(previous)) != 0:
        raise ValueError("cannot read the limits of %s: %s"
                         % (pid, os.strerror(ctypes.get_errno())))
    current = _RLimit(cur=previous.cur, max=previous.max)
    if soft is not None:
        current.cur = _value(int(soft))
    if hard is not None:
        current.max = _value(int(hard))
    if current.cur > current.max:
        raise ValueError("soft limit above hard limit for %s" % name)
    if soft is not None or hard is not None:
        if call(pid, limit, ctypes.byref(current), None) != 0:
            raise ValueError("cannot set %s for %s: %s"
                             % (name, pid, os.strerror(ctypes.get_errno())))
    return (previous.cur, previous.max)

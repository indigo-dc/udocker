# -*- coding: utf-8 -*-
"""Per-user container supervisor built on runc/crun.
Detached containers are started by a monitor process (the normal
udocker run command) whose stdio goes to a log file. runc keeps the
container state, so start/stop/kill/exec/logs/wait work without root
and without a system daemon.
"""

import calendar
import fcntl
import os
import signal
import stat
import struct
import subprocess
import sys
import termios
import threading
import time
import json
import re
import tty
from datetime import datetime, timezone

from udocker.msg import Msg
from udocker.config import Config
from udocker.selfexec import child_argv
from udocker.utils.runcenv import runc_container_id, runtime_env
from udocker.utils.containerpath import container_realpath


STATE_NAME = "state.json"
CONF_NAME = "supervisor.json"
LOG_NAME = os.path.join("logs", "container.log")
TS_LOG_NAME = os.path.join("logs", "container.ts")
STOPPING_NAME = "stopping"
HEALTH_NAME = "health.json"
HEALTH_CONFIG_NAME = "health-config.json"
STDIN_NAME = "attach.in"
UPDATE_NAME = "update.json"

# docker detach key sequence: Ctrl-P Ctrl-Q
DETACH_KEYS = "ctrl-p,ctrl-q"

# signals proxied by attach --sig-proxy (docker's behaviour)
PROXY_SIGNALS = ("SIGINT", "SIGTERM", "SIGQUIT", "SIGHUP")


def log_path(container_dir):
    """Return the path of the container stdout/stderr log"""
    return os.path.join(container_dir, LOG_NAME)


def _read_json(path):
    """Read a JSON file, return {} on any problem"""
    try:
        with open(path, "r") as filep:
            return json.load(filep)
    except (IOError, OSError, ValueError, TypeError):
        return {}


def read_state(container_dir):
    """Return the state.json contents of a container"""
    return _read_json(os.path.join(container_dir, STATE_NAME))


def read_conf(container_dir):
    """Return the supervisor.json contents of a container"""
    return _read_json(os.path.join(container_dir, CONF_NAME))


def write_conf(container_dir, argv, log, rm=False, stdin=False):
    """Persist what is needed to start the container again"""
    conf = {
        "argv": list(argv),
        "log": log,
        "runc_id": runc_container_id(os.path.basename(container_dir)),
        "rm": bool(rm),
        "stdin": bool(stdin),
    }
    try:
        with open(os.path.join(container_dir, CONF_NAME), "w") as filep:
            json.dump(conf, filep)
    except (IOError, OSError, ValueError, TypeError):
        return False
    return True


def read_update(container_dir):
    """Resource limits saved by `udocker update`, empty when absent"""
    return _read_json_file(os.path.join(container_dir, UPDATE_NAME))


def write_update(container_dir, changes):
    """Merge resource limits saved by `udocker update`"""
    update = read_update(container_dir)
    update.update(changes)
    _write_json_file(os.path.join(container_dir, UPDATE_NAME), update)


def clear_update(container_dir, keys):
    """Forget the saved update values for the given keys"""
    update = read_update(container_dir)
    changed = False
    for key in keys:
        if key in update:
            update.pop(key)
            changed = True
    if changed:
        _write_json_file(os.path.join(container_dir, UPDATE_NAME), update)


def is_running(container_dir):
    """Is the container monitor process alive"""
    state = read_state(container_dir)
    if state.get("status") not in ("running", "paused"):
        return False
    return _pid_alive(state.get("pid", 0))


def write_state(container_dir, status, exitcode=None, ports=None, pid=None):
    """Record the execution state of a container for ps
    Published ports are preserved across updates when not given.
    """
    if not isinstance(container_dir, str) or not container_dir:
        return
    state = read_state(container_dir)
    state["status"] = status
    state["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                       time.gmtime())
    if status in ("running", "paused"):
        state["pid"] = pid if pid is not None else os.getpid()
    else:
        state.pop("pid", None)
    if exitcode is not None:
        state["exitcode"] = exitcode
    elif status != "exited":
        state.pop("exitcode", None)
    if ports is not None:
        state["ports"] = list(ports)
    try:
        with open(os.path.join(container_dir, STATE_NAME), "w") as filep:
            json.dump(state, filep)
    except (IOError, OSError, ValueError, TypeError):
        pass


def reconcile(container_dir):
    """Fix the state of a container whose monitor died without writing

    Rootless engines without a control channel (P/F/S) can be killed
    from outside; ps and wait must still report them as exited.
    """
    state = read_state(container_dir)
    if state.get("status") not in ("running", "paused"):
        return state
    if _pid_alive(state.get("pid", 0)):
        return state
    write_state(container_dir, "exited", 137)
    return read_state(container_dir)


def pause(container_dir):
    """Freeze the container process group with SIGSTOP (no cgroup needed)"""
    state = read_state(container_dir)
    if state.get("status") == "paused":
        return True
    if not is_running(container_dir):
        return False
    if signal_monitor(container_dir, "STOP") != 0:
        return False
    write_state(container_dir, "paused", ports=state.get("ports"),
                pid=state.get("pid"))
    return True


def unpause(container_dir):
    """Resume a paused container with SIGCONT"""
    state = read_state(container_dir)
    if state.get("status") != "paused":
        return False
    if signal_monitor(container_dir, "CONT") != 0:
        return False
    write_state(container_dir, "running", ports=state.get("ports"),
                pid=state.get("pid"))
    return True


def _popen_kwargs():
    """Make the monitor independent from the invoking shell"""
    if sys.version_info[0] >= 3:
        return {"start_new_session": True}
    return {"preexec_fn": os.setsid}


def _devnull():
    """A readable/writable /dev/null handle"""
    return open(os.devnull, "r+")


def _pid_alive(pid):
    """Is a process alive and not a zombie"""
    try:
        pid = int(pid)
        os.kill(pid, 0)
    except (OSError, ValueError, TypeError):
        return False
    try:
        with open("/proc/%d/stat" % pid, "r") as filep:
            data = filep.read()
        state = data.rsplit(")", 1)[1].split()[0]
    except (IOError, OSError, IndexError):
        return True
    return state != "Z"


def wait_running(container_dir, proc=None, timeout=15):
    """Wait until the monitor reports the container as running"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = read_state(container_dir)
        if state.get("status") == "running":
            if proc is not None:
                if (int(state.get("pid", 0)) == proc.pid and
                        _pid_alive(proc.pid)):
                    return True
            elif _pid_alive(state.get("pid", 0)):
                return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.1)
    return False


def stdin_path(container_dir):
    """Fifo through which attach feeds the container stdin"""
    return os.path.join(container_dir, STDIN_NAME)


def _interactive_argv(argv):
    """Does the monitor command line keep the container stdin open (-i)"""
    for token in argv or []:
        token = str(token)
        if token in ("-i", "--interactive"):
            return True
        if (token.startswith("-") and not token.startswith("--") and
                "i" in token[1:]):
            return True
    return False


def _open_stdin_fifo(container_dir):
    """Create and open the stdin fifo read-write, None when impossible"""
    path = stdin_path(container_dir)
    try:
        if os.path.exists(path) and not stat.S_ISFIFO(os.stat(path).st_mode):
            os.remove(path)
        if not os.path.exists(path):
            os.mkfifo(path, 0o600)
        # read-write: the monitor keeps its own writer, so the container
        # reading stdin blocks instead of seeing EOF between attaches
        return os.open(path, os.O_RDWR)
    except (IOError, OSError, AttributeError) as error:
        Msg().err("Warning: cannot create the container stdin channel:",
                  str(error), l=Msg.WAR)
        return None


def spawn(container_id, container_dir, argv, truncate=True, timeout=15,
          interactive=None):
    """Start the monitor process for a container.
    argv is the udocker command line without the program name and
    without the detach option. interactive keeps stdin open for attach;
    when None it is derived from -i in argv.
    """
    state_path = os.path.join(container_dir, STATE_NAME)
    try:
        os.remove(state_path)
    except OSError:
        pass
    log = log_path(container_dir)
    try:
        if not os.path.isdir(os.path.dirname(log)):
            os.makedirs(os.path.dirname(log))
        logf = open(log, "wb" if truncate else "ab")
    except (IOError, OSError) as error:
        Msg().err("Error: cannot open container log:", str(error))
        return False
    stdin_fd = None
    if interactive is None:
        interactive = _interactive_argv(argv)
    if interactive:
        stdin_fd = _open_stdin_fifo(container_dir)
    devnull = _devnull()
    cmd = child_argv(argv)
    kwargs = _popen_kwargs()
    try:
        proc = subprocess.Popen(cmd, stdin=(devnull if stdin_fd is None
                                            else stdin_fd),
                                stdout=logf, stderr=logf,
                                close_fds=True, **kwargs)
    except (OSError, ValueError) as error:
        Msg().err("Error: starting container monitor:", str(error))
        return False
    finally:
        devnull.close()
        if stdin_fd is not None:
            try:
                os.close(stdin_fd)
            except OSError:
                pass
        logf.close()
    write_conf(container_dir, argv, log, stdin=stdin_fd is not None)
    if wait_running(container_dir, proc, timeout):
        return True
    # a very short command can exit before the parent observes "running":
    # the monitor is alive, the container simply finished already
    if read_state(container_dir).get("status") in ("exited", "interrupted"):
        return True
    try:
        proc.terminate()
    except OSError:
        pass
    Msg().err("Error: container did not start")
    _print_tail(log)
    return False


def _print_tail(path, lines=20):
    """Print the last lines of the container log"""
    try:
        with open(path, "r") as filep:
            content = filep.readlines()
    except (IOError, OSError):
        return
    for line in content[-lines:]:
        Msg().err(line.rstrip("\n"))


def _runc_call(container_dir, executable, args, topdir):
    """Invoke runc/crun with the container state root"""
    cmd = [executable, "--root", container_dir] + list(args)
    try:
        return subprocess.call(cmd, env=runtime_env(topdir),
                               stdout=Msg.chlderr, stderr=Msg.chlderr,
                               close_fds=True)
    except (OSError, ValueError) as error:
        Msg().err("Error: invoking runc:", str(error))
        return 1


def kill(container_dir, executable, sig="KILL", topdir=""):
    """Send a signal to the container init process"""
    rid = runc_container_id(os.path.basename(container_dir))
    status = _runc_call(container_dir, executable,
                        ["kill", rid, str(sig)], topdir)
    if status == 0:
        return 0
    return _signal_monitor(container_dir, sig)


def _signal_monitor(container_dir, sig):
    """Fallback: signal the monitor process itself"""
    state = read_state(container_dir)
    pid = state.get("pid", 0)
    try:
        number = getattr(signal, "SIG" + str(sig).replace("SIG", ""),
                         signal.SIGKILL)
        os.kill(int(pid), number)
    except (OSError, ValueError, TypeError, AttributeError):
        return 1
    return 0


def _signal_number(sig):
    """Translate a signal name or number into a signal number"""
    if re.match(r"^\d+$", str(sig)):
        return int(sig)
    name = str(sig).upper()
    if name.startswith("SIG"):
        name = name[3:]
    return getattr(signal, "SIG" + name, None)


def signal_monitor(container_dir, sig="KILL"):
    """Signal the monitor process group of a non runc container

    The monitor is spawned in its own session, so the container
    processes share its process group and all of them are signalled.
    """
    state = read_state(container_dir)
    try:
        pid = int(state.get("pid", 0))
    except (TypeError, ValueError):
        return 1
    number = _signal_number(sig)
    if number is None:
        Msg().err("Error: invalid signal:", sig)
        return 1
    try:
        os.killpg(os.getpgid(pid), number)
    except OSError:
        try:
            os.kill(pid, number)
        except OSError:
            return 1
    return 0


def _group_alive(pgid):
    """Is any process of the container process group still alive

    Zombies are ignored: a killed monitor stays a zombie until its
    parent reaps it and must not keep stop waiting.
    """
    if not pgid:
        return False
    try:
        entries = os.listdir("/proc")
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % entry, "r") as filep:
                data = filep.read()
            fields = data.rsplit(")", 1)[1].split()
            state = fields[0]
            pgrp = int(fields[2])
        except (IOError, OSError, IndexError, ValueError):
            continue
        if pgrp == int(pgid) and state != "Z":
            return True
    return False


def _monitor_group(container_dir):
    """Process group of the container monitor, None when unknown"""
    state = read_state(container_dir)
    try:
        return os.getpgid(int(state.get("pid", 0)))
    except (OSError, TypeError, ValueError):
        return None


def wait_stopped(container_dir, timeout=10):
    """Wait until the monitor and its process group are gone"""
    pgid = _monitor_group(container_dir)
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        if not is_running(container_dir) and not _group_alive(pgid):
            return True
        time.sleep(0.1)
    return False


def mark_stopped(container_dir):
    """Flag an explicit stop so a restart policy does not resurrect it"""
    try:
        with open(os.path.join(container_dir, STOPPING_NAME), "w"):
            pass
    except (IOError, OSError):
        pass


def clear_stopped(container_dir):
    """Remove the explicit-stop flag before starting a container"""
    try:
        os.remove(os.path.join(container_dir, STOPPING_NAME))
    except OSError:
        pass


def stop_monitor(container_dir, timeout=10, sig="TERM"):
    """Stop a container whose engine has no runc control channel"""
    if not is_running(container_dir):
        reconcile(container_dir)
        return 0
    mark_stopped(container_dir)
    if signal_monitor(container_dir, sig) != 0:
        return 1
    if wait_stopped(container_dir, timeout):
        write_state(container_dir, "exited", 128 + 15)
        return 0
    signal_monitor(container_dir, "KILL")
    if wait_stopped(container_dir, 3):
        write_state(container_dir, "exited", 137)
        return 0
    Msg().err("Error: container did not stop")
    return 1


def stop(container_dir, executable, timeout=10, topdir="", sig="TERM"):
    """Stop a container: signal, wait, then kill"""
    if not is_running(container_dir):
        return 0
    mark_stopped(container_dir)
    kill(container_dir, executable, sig, topdir)
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        if not is_running(container_dir):
            return 0
        time.sleep(0.1)
    kill(container_dir, executable, "KILL", topdir)
    deadline = time.time() + 3
    while time.time() < deadline:
        if not is_running(container_dir):
            return 0
        time.sleep(0.1)
    return 1


def resolve_user(container_dir, user):
    """Resolve a docker style user/group into uid:gid for runc exec"""
    if not user:
        return None
    parts = str(user).split(":", 1)
    name = parts[0]
    group = parts[1] if len(parts) > 1 else ""
    uid = gid = None
    if re.match(r"^\d+$", name):
        uid = int(name)
    else:
        uid, gid = _find_user(container_dir, name)
        if uid is None:
            return None
    if group:
        if re.match(r"^\d+$", group):
            gid = int(group)
        else:
            gid = _find_group(container_dir, group)
            if gid is None:
                return None
    if gid is None:
        return str(uid)
    return "%d:%d" % (uid, gid)


def _auth_file(container_dir, name):
    """Locate /etc/passwd or /etc/group as the container sees it.
    R modes may bind host files instead of the container ones; if the
    path cannot be resolved inside the root fall back to the host file.
    """
    path = container_realpath(container_dir + "/ROOT", name)
    if path and os.path.isfile(path):
        return path
    if os.path.isfile(name):
        return name
    return ""


def _find_user(container_dir, name):
    """Find uid and gid by name in the container or host passwd"""
    path = _auth_file(container_dir, "/etc/passwd")
    try:
        with open(path, "r") as filep:
            for line in filep:
                fields = line.split(":")
                if fields[0] == name and len(fields) > 3:
                    return (int(fields[2]), int(fields[3]))
    except (IOError, OSError, ValueError):
        pass
    return (None, None)


def _find_group(container_dir, name):
    """Find gid by name in the container or host group"""
    path = _auth_file(container_dir, "/etc/group")
    try:
        with open(path, "r") as filep:
            for line in filep:
                fields = line.split(":")
                if fields[0] == name and len(fields) > 2:
                    return int(fields[2])
    except (IOError, OSError, ValueError):
        pass
    return None


def exec_command(container_dir, executable, command,
                 user=None, workdir=None, env_vars=None, tty=False,
                 topdir="", capture=False, no_new_privs=False):
    """Execute a command inside a running container with runc exec"""
    rid = runc_container_id(os.path.basename(container_dir))
    args = [executable, "--root", container_dir, "exec"]
    if user:
        args.extend(["--user", user])
    if workdir:
        args.extend(["--cwd", workdir])
    for item in env_vars or []:
        args.extend(["--env", item])
    if tty:
        args.append("--tty")
    if no_new_privs:
        args.append("--no-new-privs")
    args.append(rid)
    args.extend(command)
    Msg().out("Debug: runc exec:", " ".join(args), l=Msg.DBG)
    if capture:
        try:
            completed = subprocess.run(
                args, env=runtime_env(topdir), close_fds=True,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True)
            return (completed.returncode, completed.stdout or "")
        except (OSError, ValueError) as error:
            Msg().err("Error: invoking runc exec:", str(error))
            return (1, str(error))
    try:
        return subprocess.call(args, env=runtime_env(topdir),
                               close_fds=True)
    except (OSError, ValueError) as error:
        Msg().err("Error: invoking runc exec:", str(error))
        return 1


def wait(container_dir, timeout=None):
    """Wait for the container to stop, return its exit code"""
    deadline = None
    if timeout:
        deadline = time.time() + float(timeout)
    while is_running(container_dir):
        if deadline is not None and time.time() > deadline:
            return None
        time.sleep(0.1)
    reconcile(container_dir)
    state = read_state(container_dir)
    return state.get("exitcode")


def ts_log_path(container_dir):
    """Return the path of the timestamped container log sidecar"""
    return os.path.join(container_dir, TS_LOG_NAME)


def _stamp_epoch(line):
    """Epoch of a 'RFC3339 line' record, None when it does not parse."""
    stamp, separator, _ = line.partition(b" ")
    if not separator:
        return None
    text = stamp.decode("ascii", "replace").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _strip_stamp(line):
    """Drop the RFC3339 prefix of a timestamped log record"""
    _, separator, rest = line.partition(b" ")
    return rest if separator else line


def _select(content, since, until, timestamps):
    """Filter timestamped log records by time, optionally keep the stamp."""
    if since is None and until is None and not timestamps:
        return content
    selected = []
    for line in content.splitlines(True):
        epoch = _stamp_epoch(line)
        if epoch is None:
            selected.append(line)
            continue
        if since is not None and epoch < since:
            continue
        if until is not None and epoch > until:
            continue
        selected.append(line if timestamps else _strip_stamp(line))
    return b"".join(selected)


def logs(container_dir, follow=False, tail=None, since=None, until=None,
         timestamps=False):
    """Print the container stdout/stderr log"""
    stamped = since is not None or until is not None or timestamps
    path = ts_log_path(container_dir) if stamped else log_path(container_dir)
    if (stamped and not os.path.exists(path) and
            os.path.exists(log_path(container_dir))):
        Msg().out("Warning: no timestamps recorded for this container,"
                  " showing the log without them", l=Msg.WAR)
        path = log_path(container_dir)
        since = until = None
        timestamps = False
    try:
        filep = open(path, "rb")
    except (IOError, OSError):
        Msg().err("Error: no logs for this container")
        return 1
    try:
        content = filep.read()
        offset = len(content)
        content = _select(content, since, until, timestamps)
        if tail:
            lines = content.splitlines(True)
            content = b"".join(lines[-int(tail):])
        _write_bytes(content)
        if not follow:
            return 0
        while True:
            size = FileSize(path)
            if size > offset:
                filep.seek(offset)
                data = filep.read()
                offset += len(data)
                _write_bytes(_select(data, since, until, timestamps))
            if not is_running(container_dir) and FileSize(path) <= offset:
                return 0
            time.sleep(0.2)
    finally:
        filep.close()


def parse_detach_keys(spec=None):
    """Translate docker's --detach-keys into the byte sequence it means

    Accepted forms are the docker ones: comma separated keys, each either
    a single character or a ctrl-<character> combination.
    """
    sequence = b""
    for part in str(spec if spec is not None else DETACH_KEYS).split(","):
        part = part.strip()
        if part.lower().startswith("ctrl-"):
            char = part[5:]
            if len(char) != 1:
                raise ValueError("'%s' is not a ctrl-<character> key" % part)
            sequence += bytes(bytearray([ord(char.upper()) & 0x1f]))
        elif len(part) == 1:
            sequence += part.encode("utf-8")
        else:
            raise ValueError("'%s' is not a single character" % part)
    if not sequence:
        raise ValueError("empty detach key sequence")
    return sequence


class DetachMatcher(object):
    """Byte level matcher for the docker detach key sequence

    Bytes that may be the beginning of the sequence are held back, so a
    partially typed sequence is not sent to the container unless it breaks.
    """

    def __init__(self, sequence):
        self.sequence = sequence
        self.held = b""
        self.triggered = False

    def feed(self, data):
        """Return the bytes to forward; triggered is set on a full match"""
        output = b""
        for pos in range(len(data)):
            char = data[pos:pos + 1]
            attempt = self.held + char
            if self.sequence.startswith(attempt):
                self.held = attempt
                if self.held == self.sequence:
                    self.held = b""
                    self.triggered = True
                    break
                continue
            if self.sequence.startswith(char):
                output += self.held
                self.held = char
            else:
                output += self.held + char
                self.held = b""
        return output


def _attach_stdin_fd(container_dir):
    """Open the monitor stdin fifo for writing, None when not available"""
    try:
        fd = os.open(stdin_path(container_dir), os.O_WRONLY | os.O_NONBLOCK)
    except (IOError, OSError):
        return None
    try:
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
    except (IOError, OSError, AttributeError):
        pass
    return fd


def _write_all(fd, data):
    """Write all bytes to a blocking descriptor, False on error"""
    while data:
        try:
            written = os.write(fd, data)
        except (IOError, OSError):
            return False
        if written <= 0:
            return False
        data = data[written:]
    return True


def _relay_stdin(fd, matcher, detached):
    """Copy the local stdin into the container stdin fifo"""
    try:
        local_fd = sys.stdin.fileno()
    except (AttributeError, IOError, OSError, ValueError):
        return
    while not detached.is_set():
        try:
            data = os.read(local_fd, 1024)
        except (IOError, OSError, ValueError):
            return
        if not data:
            return
        payload = matcher.feed(data)
        if fd is not None and payload and not _write_all(fd, payload):
            return
        if matcher.triggered:
            detached.set()
            return


def _stopped_exit_code(state, last_signal=None):
    """Exit code of a stopped container for attach

    A monitor interrupted by a signal records no exit code; docker would
    report 128+signal, so the signal proxied by attach is used, with SIGINT
    as the default for an interrupted monitor.
    """
    status = state.get("exitcode")
    if status is not None:
        return status
    number = _signal_number(last_signal) if last_signal else None
    if number:
        return 128 + number
    if state.get("status") == "interrupted":
        return 130
    return 1


RESIZE_NAME = "resize"


def resize_path(container_dir):
    """Path of the terminal size channel read by the container pty"""
    return os.path.join(container_dir, RESIZE_NAME)


def terminal_size():
    """(columns, rows) of this terminal, None when there is none"""
    for stream in (sys.stdout, sys.stdin):
        try:
            packed = fcntl.ioctl(stream.fileno(), termios.TIOCGWINSZ,
                                 struct.pack("HHHH", 0, 0, 0, 0))
            (rows, columns, dummy, dummy2) = struct.unpack("HHHH", packed)
        except (IOError, OSError, AttributeError, ValueError, struct.error):
            continue
        if rows and columns:
            return (columns, rows)
    return None


def write_resize(container_dir, last=None):
    """Publish this terminal size for the container pty, last when equal"""
    size = terminal_size()
    if not size:
        return last
    payload = "%dx%d" % size
    if payload == last:
        return last
    try:
        with open(resize_path(container_dir), "w") as filep:
            filep.write(payload)
    except (IOError, OSError):
        return last
    return payload


def replay_log(container_dir, offset=0):
    """Print the container log from offset and return its exit code"""
    try:
        logf = open(log_path(container_dir), "rb")
    except (IOError, OSError):
        logf = None
    if logf is not None:
        try:
            logf.seek(offset)
            stream = getattr(sys.stdout, "buffer", sys.stdout)
            while True:
                chunk = logf.read(65536)
                if not chunk:
                    break
                stream.write(chunk)
            stream.flush()
        except (IOError, OSError, ValueError):
            pass
        finally:
            logf.close()
    state = read_state(container_dir)
    try:
        return int(state.get("exitcode") or 0)
    except (TypeError, ValueError):
        return 0


def attach(container_dir, no_stdin=False, detach_keys=DETACH_KEYS,
           sig_proxy=True, kill_func=None, offset=None,
           replay_exited=False):
    """Relay the stdio of a detached container to this terminal

    Output is followed from the container log (docker attach does not
    replay history), stdin is written to the fifo the monitor keeps open
    for containers started with -i.  Returns the container exit code, or
    0 when the detach key sequence was typed.
    """
    conf = read_conf(container_dir)
    if not conf:
        Msg().err("Error: container was not started with -d;"
                  " attach needs the container monitor")
        return 1
    if not is_running(container_dir):
        if replay_exited:
            return replay_log(container_dir, offset or 0)
        Msg().err("Error: container is not running")
        return 1
    try:
        keys = parse_detach_keys(detach_keys)
    except ValueError as error:
        Msg().err("Error: invalid --detach-keys:", str(error))
        return 1
    log = log_path(container_dir)
    try:
        logf = open(log, "rb")
    except (IOError, OSError):
        Msg().err("Error: no output available for this container")
        return 1
    detached = threading.Event()
    matcher = DetachMatcher(keys)
    stdin_fd = None
    saved_term = None
    if not no_stdin and sys.stdin.isatty():
        # raw mode before the reader starts, so detach keys typed right
        # away are not held back by the canonical line discipline
        try:
            saved_term = termios.tcgetattr(sys.stdin.fileno())
            tty.setraw(sys.stdin.fileno())
        except (termios.error, IOError, OSError, ValueError):
            saved_term = None
    if not no_stdin:
        if conf.get("stdin"):
            stdin_fd = _attach_stdin_fd(container_dir)
            if stdin_fd is None:
                Msg().out("Warning: container stdin is not available",
                          l=Msg.WAR)
        else:
            Msg().out("Debug: container stdin is closed; run with -i to"
                      " keep it open", l=Msg.DBG)
        threading.Thread(target=_relay_stdin,
                         args=(stdin_fd, matcher, detached),
                         daemon=True).start()
    pending = []
    saved_signal = {}
    resized = []

    def resize_handler(dummy_signum, dummy_frame):
        resized.append(True)

    try:
        saved_signal[signal.SIGWINCH] = signal.signal(signal.SIGWINCH,
                                                      resize_handler)
    except (OSError, ValueError, RuntimeError, AttributeError):
        pass
    last_resize = write_resize(container_dir)
    if kill_func is not None:
        for name in PROXY_SIGNALS:
            number = getattr(signal, name, None)
            if number is None:
                continue

            def handler(dummy_signum, dummy_frame, name=name):
                pending.append(name)

            try:
                saved_signal[number] = signal.signal(number, handler)
            except (OSError, ValueError, RuntimeError):
                pass
    status = None
    last_signal = None
    try:
        if offset is None:
            logf.seek(0, os.SEEK_END)
        else:
            logf.seek(offset)
        offset = logf.tell()
        while True:
            while pending:
                name = pending.pop(0)
                if not sig_proxy:
                    continue
                last_signal = name
                try:
                    kill_func(last_signal)
                except (OSError, ValueError):
                    pass
            if resized:
                resized.clear()
                last_resize = write_resize(container_dir, last_resize)
            if detached.is_set():
                status = 0
                break
            size = FileSize(log)
            if size > offset:
                logf.seek(offset)
                data = logf.read()
                offset += len(data)
                _write_bytes(data)
            if not is_running(container_dir):
                before = read_state(container_dir)
                state = reconcile(container_dir)
                if FileSize(log) <= offset:
                    if last_signal and before.get("exitcode") is None:
                        # the signal proxied by attach killed the monitor
                        # before it could record an exit code: report what
                        # docker would, 128+signal
                        number = _signal_number(last_signal)
                        status = 128 + number if number else 1
                    else:
                        status = _stopped_exit_code(state, last_signal)
                    break
            time.sleep(0.1)
    finally:
        if saved_term is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN,
                                  saved_term)
            except (termios.error, IOError, OSError, ValueError):
                pass
        for number in saved_signal:
            try:
                signal.signal(number, saved_signal[number])
            except (OSError, ValueError, RuntimeError):
                pass
        logf.close()
        if stdin_fd is not None:
            try:
                os.close(stdin_fd)
            except OSError:
                pass
    try:
        return int(status or 0)
    except (TypeError, ValueError):
        return 0


class LogTee(object):
    """Record docker style per-line timestamps for a detached container.

    The monitor process inherits the raw log file as stdout/stderr, so the
    timestamps cannot be recovered afterwards.  In monitor mode the fds are
    redirected into a pipe and a thread copies every chunk to the raw log
    plus a timestamped sidecar log that `logs --since/--until/--timestamps`
    reads.
    """

    def __init__(self, container_dir):
        self.container_dir = container_dir
        self.read_fd = None
        self.saved_fd = None
        self.thread = None

    def start(self):
        """Redirect stdout/stderr through the timestamping relay"""
        if not isinstance(self.container_dir, str):
            return False
        try:
            self.saved_fd = os.dup(1)
            read_fd, write_fd = os.pipe()
            os.dup2(write_fd, 1)
            os.dup2(write_fd, 2)
            os.close(write_fd)
        except OSError:
            return False
        self.read_fd = read_fd
        self.thread = threading.Thread(target=self._relay, daemon=True)
        self.thread.start()
        return True

    def _relay(self):
        """Copy the pipe to the raw log and to the timestamped sidecar"""
        stamped = None
        try:
            stamped = open(ts_log_path(self.container_dir), "ab")
        except (IOError, OSError):
            stamped = None
        pending = b""
        while True:
            try:
                chunk = os.read(self.read_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            try:
                os.write(self.saved_fd, chunk)
            except OSError:
                pass
            if stamped is None:
                continue
            pending += chunk
            lines = pending.split(b"\n")
            pending = lines.pop()
            for line in lines:
                self._write_stamp(stamped, line)
        if pending and stamped is not None:
            self._write_stamp(stamped, pending)
        if stamped is not None:
            stamped.close()

    @staticmethod
    def _write_stamp(handle, line):
        """Write one timestamped record"""
        stamp = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ").encode("ascii")
        try:
            handle.write(stamp + b" " + line + b"\n")
            handle.flush()
        except (IOError, OSError, ValueError):
            pass


def FileSize(path):
    """Size of a file, -1 when missing"""
    try:
        return os.path.getsize(path)
    except OSError:
        return -1


def _write_bytes(data):
    """Write bytes to stdout in a py2/py3 compatible way"""
    if not data:
        return
    try:
        sys.stdout.buffer.write(data)
    except AttributeError:
        sys.stdout.write(data)
    try:
        sys.stdout.flush()
    except (IOError, OSError):
        pass


def _read_json_file(path):
    """Read a JSON mapping from a file, empty dict on any problem"""
    try:
        with open(path, "r") as filep:
            data = json.load(filep)
    except (IOError, OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_file(path, data):
    try:
        with open(path, "w") as filep:
            json.dump(data, filep)
    except (IOError, OSError, ValueError, TypeError):
        pass


def _timestamp_epoch(timestamp):
    """Epoch seconds of an ISO-8601 UTC timestamp, None when invalid"""
    try:
        return calendar.timegm(
            time.strptime(str(timestamp)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError, OverflowError):
        return None


def health_config(container_dir):
    """Healthcheck configuration saved by run, empty when absent"""
    return _read_json_file(os.path.join(container_dir, HEALTH_CONFIG_NAME))


def write_health_config(container_dir, config):
    """Store the merged healthcheck configuration of a container"""
    if config:
        _write_json_file(os.path.join(container_dir, HEALTH_CONFIG_NAME),
                         config)


def health_status(container_dir):
    """Last healthcheck result, empty when absent"""
    return _read_json_file(os.path.join(container_dir, HEALTH_NAME))


def _health_command(test):
    """Command arguments from a docker Healthcheck Test list"""
    test = [str(item) for item in (test or [])]
    if not test or test[0] == "NONE":
        return []
    if test[0] == "CMD-SHELL":
        return ["/bin/sh", "-c", " ".join(test[1:])]
    return test[1:]


def healthcheck_once(container_dir, runner, topdir=""):
    """Run one healthcheck, update health.json, return the new status

    runner is the runc executable for Rn modes, or a callable taking the
    command and returning (exit code, output) for the P/F exec path.
    """
    config = health_config(container_dir)
    command = _health_command(config.get("Test"))
    if not command:
        return ""
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if callable(runner):
        (exit_code, output) = runner(command)
    else:
        options = _read_json_file(os.path.join(container_dir, "runopts.json"))
        no_new_privs = bool(isinstance(options, dict)
                            and options.get("nonewprivs"))
        (exit_code, output) = exec_command(container_dir, runner, command,
                                           topdir=topdir, capture=True,
                                           no_new_privs=no_new_privs)
    previous = health_status(container_dir)
    log = previous.get("Log")
    if not isinstance(log, list):
        log = []
    log.append({
        "Start": started,
        "End": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ExitCode": exit_code,
        "Output": str(output)[:1000],
    })
    del log[:-5]
    try:
        streak = int(previous.get("FailingStreak") or 0)
    except (TypeError, ValueError):
        streak = 0
    try:
        retries = int(config.get("Retries") or 3)
    except (TypeError, ValueError):
        retries = 3
    try:
        start_period = float(config.get("StartPeriod") or 0)
    except (TypeError, ValueError):
        start_period = 0.0
    state = read_state(container_dir)
    started_epoch = _timestamp_epoch(state.get("timestamp"))
    in_start_period = (start_period and started_epoch is not None and
                       time.time() - started_epoch < start_period)
    if in_start_period:
        status = "starting"
        streak = 0
    elif exit_code == 0:
        status = "healthy"
        streak = 0
    else:
        streak += 1
        status = "unhealthy" if streak >= retries else "starting"
    health = {"Status": status, "FailingStreak": streak, "Log": log}
    _write_json_file(os.path.join(container_dir, HEALTH_NAME), health)
    return status


def healthcheck_loop(container_dir, runner, topdir="", stop_event=None):
    """Run healthchecks until the container stops or stop_event is set"""
    config = health_config(container_dir)
    if not _health_command(config.get("Test")):
        return
    try:
        interval = float(config.get("Interval") or 30)
    except (TypeError, ValueError):
        interval = 30.0
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        if read_state(container_dir).get("status") not in ("running",
                                                          "paused"):
            return
        healthcheck_once(container_dir, runner, topdir)
        deadline = time.time() + interval
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return
            if read_state(container_dir).get("status") not in ("running",
                                                              "paused"):
                return
            time.sleep(0.2)

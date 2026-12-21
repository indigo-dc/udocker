# -*- coding: utf-8 -*-
"""Best-effort CPU quota for containers without cgroups.

Docker's --cpus is a cgroup CPU bandwidth limit.  Rootless we approximate
it by sampling the CPU time of the engine process tree and pausing that
tree with SIGSTOP/SIGCONT when it exceeds the quota for a window.
"""

import os
import signal
import threading

TICKS = os.sysconf("SC_CLK_TCK")

# quota file rewritten by `udocker update --cpus` while the limiter runs
QUOTA_NAME = "cpus"


def _stat(pid):
    """Return (ppid, cpu ticks) of a process, None when it is gone."""
    try:
        with open("/proc/%d/stat" % pid, "r") as filep:
            fields = filep.read().rsplit(")", 1)[1].split()
        return (int(fields[1]), int(fields[11]) + int(fields[12]))
    except (IOError, OSError, IndexError, ValueError):
        return None


def _processes(root):
    """Return {pid: cpu ticks} for the descendants of root."""
    procs = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            info = _stat(int(name))
            if info is not None:
                procs[int(name)] = info
    result = {}
    for pid in procs:
        ticks = procs[pid][1]
        current = pid
        seen = set()
        while current in procs and current not in seen:
            seen.add(current)
            (ppid, dummy) = procs[current]
            if ppid == root:
                result[pid] = ticks
                break
            if ppid <= 1:
                break
            current = ppid
    return result


class CpuLimiter(threading.Thread):
    """Pause the engine process tree when its CPU usage exceeds the quota."""

    def __init__(self, cpus, interval=0.1, path=""):
        super().__init__(daemon=True)
        self.cpus = float(cpus)
        self.interval = interval
        self.path = path
        self._event = threading.Event()
        self._stopped = []

    def start(self):
        """Advertise the live quota before the sampling thread starts."""
        self.write_quota(self.cpus)
        super().start()

    def write_quota(self, value):
        """Store the quota so update can change it while the thread runs."""
        if not self.path:
            return
        try:
            with open(self.path, "w") as filep:
                filep.write(str(value))
        except (IOError, OSError, ValueError, TypeError):
            pass

    def quota(self):
        """The quota currently in force, update may have replaced it."""
        if self.path:
            try:
                with open(self.path, "r") as filep:
                    value = float(filep.read().strip())
                if value > 0:
                    return value
            except (IOError, OSError, ValueError):
                pass
        return self.cpus

    def run(self):
        root = os.getpid()
        while not self._event.is_set():
            before = sum(_processes(root).values())
            if self._event.wait(self.interval):
                break
            after = sum(_processes(root).values())
            quota = self.quota()
            allowed = quota * self.interval * TICKS
            if allowed > 0 and after - before > allowed:
                over = min((after - before) / allowed - 1.0, 10.0)
                self._pause(self.interval * max(over, 0.0))

    def _pause(self, seconds):
        self._stopped = list(_processes(os.getpid()))
        for pid in self._stopped:
            try:
                os.kill(pid, signal.SIGSTOP)
            except OSError:
                pass
        self._event.wait(seconds)
        for pid in self._stopped:
            try:
                os.kill(pid, signal.SIGCONT)
            except OSError:
                pass
        self._stopped = []

    def stop(self):
        """Stop sampling and make sure nothing is left suspended."""
        self._event.set()
        if self.path:
            try:
                os.remove(self.path)
            except OSError:
                pass
        if self.is_alive():
            self.join(self.interval * 2)
        for pid in self._stopped:
            try:
                os.kill(pid, signal.SIGCONT)
            except OSError:
                pass
        self._stopped = []

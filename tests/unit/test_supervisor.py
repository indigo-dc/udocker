#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
udocker unit tests: per-user supervisor built on runc/crun
"""

import fcntl
import json
import os
import shutil
import stat
import struct
import tempfile
import termios
from unittest import TestCase, main
from unittest.mock import Mock, patch

from udocker import supervisor
from udocker.engine.base import ExecutionEngineCommon


class SupervisorTestCase(TestCase):
    """Test the rootless container supervisor helpers"""

    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        self.container_id = "CID"
        self.container_dir = os.path.join(self.base, "containers",
                                          self.container_id)
        os.makedirs(os.path.join(self.container_dir, "ROOT"))

    def _state(self, data):
        with open(os.path.join(self.container_dir,
                               supervisor.STATE_NAME), "w") as filep:
            json.dump(data, filep)

    def test_01_state_and_conf(self):
        """Test01 state and supervisor config round trip"""
        self._state({"status": "exited", "exitcode": 3})
        self.assertEqual(supervisor.read_state(self.container_dir)
                         ["status"], "exited")
        self.assertTrue(supervisor.write_conf(
            self.container_dir, ["run", "CID"], "/tmp/log"))
        conf = supervisor.read_conf(self.container_dir)
        self.assertEqual(conf["argv"], ["run", "CID"])
        self.assertEqual(conf["runc_id"], "udocker-CID")

    def test_02_is_running(self):
        """Test02 only a live monitor counts as running"""
        self._state({"status": "running", "pid": os.getpid()})
        self.assertTrue(supervisor.is_running(self.container_dir))
        self._state({"status": "running", "pid": 2147483647})
        self.assertFalse(supervisor.is_running(self.container_dir))
        self._state({"status": "exited", "exitcode": 0})
        self.assertFalse(supervisor.is_running(self.container_dir))

    def test_03_resolve_user(self):
        """Test03 resolve container user and group to uid:gid"""
        etcdir = os.path.join(self.container_dir, "ROOT", "etc")
        os.makedirs(etcdir)
        with open(os.path.join(etcdir, "passwd"), "w") as filep:
            filep.write("root:x:0:0:root:/root:/bin/sh\n")
            filep.write("app:x:1000:1001:App:/home/app:/bin/sh\n")
        with open(os.path.join(etcdir, "group"), "w") as filep:
            filep.write("app:x:1001:\n")
        self.assertEqual(supervisor.resolve_user(self.container_dir, "app"),
                         "1000:1001")
        self.assertEqual(supervisor.resolve_user(self.container_dir,
                                                 "app:app"), "1000:1001")
        self.assertEqual(supervisor.resolve_user(self.container_dir, "1000"),
                         "1000")
        self.assertIsNone(supervisor.resolve_user(self.container_dir,
                                                  "missing"))

    def test_04_exec_command(self):
        """Test04 runc exec gets user, workdir, env and the command"""
        with patch('udocker.supervisor.subprocess.call',
                   return_value=7) as mock_call:
            status = supervisor.exec_command(
                self.container_dir, "/usr/bin/runc", ["echo", "hi"],
                user="1000:1001", workdir="/app", env_vars=["A=1"],
                topdir=self.base, no_new_privs=True)
        self.assertEqual(status, 7)
        args = mock_call.call_args[0][0]
        self.assertEqual(args[0], "/usr/bin/runc")
        self.assertIn("--root", args)
        self.assertIn(self.container_dir, args)
        self.assertIn("exec", args)
        self.assertIn("--user", args)
        self.assertIn("1000:1001", args)
        self.assertIn("--cwd", args)
        self.assertIn("--env", args)
        self.assertIn("--no-new-privs", args)
        self.assertEqual(args[-2:], ["echo", "hi"])

        with patch('udocker.supervisor.subprocess.call',
                   return_value=0) as mock_call:
            supervisor.exec_command(self.container_dir, "/usr/bin/runc",
                                    ["echo", "hi"], topdir=self.base)
        self.assertNotIn("--no-new-privs", mock_call.call_args[0][0])

    def test_05_kill(self):
        """Test05 kill uses the runc container id"""
        with patch('udocker.supervisor._runc_call',
                   return_value=0) as mock_runc:
            status = supervisor.kill(self.container_dir, "/usr/bin/runc",
                                     "TERM", self.base)
        self.assertEqual(status, 0)
        args = mock_runc.call_args[0][2]
        self.assertEqual(args, ["kill", "udocker-CID", "TERM"])

    def test_06_stop(self):
        """Test06 stop signals and waits for the monitor to exit"""
        self._state({"status": "running", "pid": os.getpid()})
        with patch('udocker.supervisor.is_running',
                   side_effect=[True, False]), \
                patch('udocker.supervisor.kill', return_value=0) as mock_kill:
            status = supervisor.stop(self.container_dir, "/usr/bin/runc",
                                     1, self.base)
        self.assertEqual(status, 0)
        self.assertTrue(mock_kill.called)

    def test_07_wait(self):
        """Test07 wait returns the recorded exit code"""
        self._state({"status": "exited", "exitcode": 5})
        self.assertEqual(supervisor.wait(self.container_dir), 5)

    def test_08_logs_tail(self):
        """Test08 logs --tail prints the last lines"""
        logdir = os.path.join(self.container_dir, "logs")
        os.makedirs(logdir)
        with open(os.path.join(logdir, "container.log"), "w") as filep:
            filep.write("one\ntwo\nthree\n")
        with patch('udocker.supervisor._write_bytes') as mock_write:
            status = supervisor.logs(self.container_dir, False, 2)
        self.assertEqual(status, 0)
        self.assertEqual(mock_write.call_args[0][0], b"two\nthree\n")

    def test_09_spawn(self):
        """Test09 spawn starts the monitor and stores the config"""
        proc = Mock()
        proc.pid = os.getpid()
        proc.poll.return_value = None
        with patch('udocker.supervisor.subprocess.Popen',
                   return_value=proc) as mock_popen, \
                patch('udocker.supervisor.wait_running',
                      return_value=True), \
                patch('udocker.supervisor._devnull'):
            status = supervisor.spawn(self.container_id, self.container_dir,
                                      ["run", "CID"])
        self.assertTrue(status)
        cmd = mock_popen.call_args[0][0]
        self.assertEqual(cmd[:3], [supervisor.sys.executable, "-m",
                                   "udocker.maincmd"])
        self.assertEqual(cmd[3:], ["run", "CID"])
        conf = supervisor.read_conf(self.container_dir)
        self.assertEqual(conf["argv"], ["run", "CID"])


    def test_10_pause_resume(self):
        """Test10 pause/unpause keep the pid and flip the state"""
        self._state({"status": "running", "pid": os.getpid(), "ports": []})
        self.assertTrue(supervisor.is_running(self.container_dir))
        with patch('udocker.supervisor.signal_monitor',
                   return_value=0) as mock_signal:
            self.assertTrue(supervisor.pause(self.container_dir))
        state = supervisor.read_state(self.container_dir)
        self.assertEqual(state["status"], "paused")
        self.assertEqual(state["pid"], os.getpid())
        self.assertTrue(supervisor.is_running(self.container_dir))
        with patch('udocker.supervisor.signal_monitor',
                   return_value=0) as mock_signal:
            self.assertTrue(supervisor.unpause(self.container_dir))
        self.assertEqual(supervisor.read_state(self.container_dir)["status"],
                         "running")
        self.assertEqual(mock_signal.call_args[0][1], "CONT")

    def test_11_reconcile_paused_dead(self):
        """Test11 a paused container with a dead pid reconciles to exited"""
        self._state({"status": "paused", "pid": 999999})
        state = supervisor.reconcile(self.container_dir)
        self.assertEqual(state["status"], "exited")
        self.assertEqual(state["exitcode"], 137)


    def test_12_stop_marker(self):
        """Test12 explicit stop marker and short-exit spawn"""
        supervisor.mark_stopped(self.container_dir)
        self.assertTrue(os.path.exists(
            os.path.join(self.container_dir, supervisor.STOPPING_NAME)))
        supervisor.clear_stopped(self.container_dir)
        self.assertFalse(os.path.exists(
            os.path.join(self.container_dir, supervisor.STOPPING_NAME)))
        proc = Mock()
        proc.pid = os.getpid()
        proc.poll.return_value = None
        with patch('udocker.supervisor.subprocess.Popen',
                   return_value=proc), \
                patch('udocker.supervisor.wait_running',
                      return_value=False), \
                patch('udocker.supervisor.read_state',
                      return_value={"status": "exited"}), \
                patch('udocker.supervisor._devnull'):
            self.assertTrue(supervisor.spawn(
                self.container_id, self.container_dir, ["run", "CID"]))


    def test_13_healthcheck(self):
        """Test13 healthcheck_once writes healthy/unhealthy status"""
        import time
        config = {"Test": ["CMD-SHELL", "true"], "Interval": 1,
                  "Timeout": 1, "Retries": 2, "StartPeriod": 0}
        supervisor.write_health_config(self.container_dir, config)
        self._state({"status": "running", "pid": os.getpid(),
                     "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                time.gmtime())})
        with patch('udocker.supervisor.exec_command',
                   return_value=(0, "ok")):
            self.assertEqual(supervisor.healthcheck_once(
                self.container_dir, "runc"), "healthy")
        health = supervisor.health_status(self.container_dir)
        self.assertEqual(health["Status"], "healthy")
        self.assertEqual(len(health["Log"]), 1)
        with patch('udocker.supervisor.exec_command',
                   return_value=(1, "bad")):
            supervisor.healthcheck_once(self.container_dir, "runc")
            self.assertEqual(supervisor.health_status(
                self.container_dir)["Status"], "starting")
            supervisor.healthcheck_once(self.container_dir, "runc")
        health = supervisor.health_status(self.container_dir)
        self.assertEqual(health["Status"], "unhealthy")
        self.assertEqual(health["FailingStreak"], 2)

    def test_13b_healthcheck_runner(self):
        """Test13b a callable runner replaces the runc exec call"""
        import time
        config = {"Test": ["CMD-SHELL", "true"], "Interval": 1,
                  "Timeout": 1, "Retries": 2, "StartPeriod": 0}
        supervisor.write_health_config(self.container_dir, config)
        self._state({"status": "running", "pid": os.getpid(),
                     "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                time.gmtime())})
        runner = Mock(return_value=(0, "ok"))
        with patch('udocker.supervisor.exec_command') as mock_exec:
            status = supervisor.healthcheck_once(self.container_dir, runner)
        self.assertEqual(status, "healthy")
        self.assertFalse(mock_exec.called)
        runner.assert_called_once_with(["/bin/sh", "-c", "true"])
        health = supervisor.health_status(self.container_dir)
        self.assertEqual(health["Log"][-1]["Output"], "ok")

    def test_14_detach_keys(self):
        """Test14 docker detach keys parse into the byte sequence"""
        self.assertEqual(supervisor.parse_detach_keys(), b"\x10\x11")
        self.assertEqual(supervisor.parse_detach_keys("ctrl-a"), b"\x01")
        self.assertEqual(supervisor.parse_detach_keys("a,b"), b"ab")
        for invalid in ("ctrl-pq", "ab", "", "ctrl-"):
            with self.assertRaises(ValueError):
                supervisor.parse_detach_keys(invalid)

    def test_15_detach_matcher(self):
        """Test15 a possible detach sequence is held back until it breaks"""
        matcher = supervisor.DetachMatcher(b"\x10\x11")
        self.assertEqual(matcher.feed(b"hello"), b"hello")
        self.assertFalse(matcher.triggered)
        self.assertEqual(matcher.feed(b"ab\x10"), b"ab")
        self.assertFalse(matcher.triggered)
        self.assertEqual(matcher.feed(b"\x11"), b"")
        self.assertTrue(matcher.triggered)
        matcher = supervisor.DetachMatcher(b"\x10\x11")
        self.assertEqual(matcher.feed(b"\x10x"), b"\x10x")
        self.assertFalse(matcher.triggered)
        matcher = supervisor.DetachMatcher(b"\x10\x11")
        self.assertEqual(matcher.feed(b"\x10\x10\x11"), b"\x10")
        self.assertTrue(matcher.triggered)

    def test_16_spawn_stdin(self):
        """Test16 -i gives the monitor a fifo stdin and records it"""
        proc = Mock()
        proc.pid = os.getpid()
        proc.poll.return_value = None
        with patch('udocker.supervisor.subprocess.Popen',
                   return_value=proc) as mock_popen, \
                patch('udocker.supervisor.wait_running', return_value=True), \
                patch('udocker.supervisor._devnull'):
            self.assertTrue(supervisor.spawn(self.container_id,
                                             self.container_dir,
                                             ["run", "-i", "CID"]))
        self.assertTrue(supervisor.read_conf(self.container_dir)["stdin"])
        path = supervisor.stdin_path(self.container_dir)
        self.assertTrue(stat.S_ISFIFO(os.stat(path).st_mode))
        self.assertTrue(isinstance(mock_popen.call_args[1]["stdin"], int))
        with patch('udocker.supervisor.subprocess.Popen',
                   return_value=proc), \
                patch('udocker.supervisor.wait_running', return_value=True), \
                patch('udocker.supervisor._devnull'):
            self.assertTrue(supervisor.spawn(self.container_id,
                                             self.container_dir,
                                             ["run", "CID"]))
        self.assertFalse(supervisor.read_conf(self.container_dir)["stdin"])

    def test_17_attach_requires_monitor(self):
        """Test17 attach needs a monitor and a running container"""
        self._state({"status": "running", "pid": os.getpid()})
        with patch('udocker.supervisor.Msg'):
            self.assertEqual(supervisor.attach(self.container_dir), 1)
        supervisor.write_conf(self.container_dir, ["run", "CID"], "/tmp/log")
        self._state({"status": "exited", "exitcode": 0})
        with patch('udocker.supervisor.Msg'):
            self.assertEqual(supervisor.attach(self.container_dir), 1)

    def test_18_attach_streams_and_returns_exit_code(self):
        """Test18 attach prints new log data and returns the exit code"""
        supervisor.write_conf(self.container_dir, ["run", "CID"], "/tmp/log")
        logdir = os.path.join(self.container_dir, "logs")
        os.makedirs(logdir)
        logfile = os.path.join(logdir, "container.log")
        open(logfile, "wb").close()
        self._state({"status": "exited", "exitcode": 7})
        calls = {"count": 0}
        written = []

        def fake_running(dummy_dir):
            calls["count"] += 1
            if calls["count"] == 1:
                return True
            if calls["count"] == 2:
                with open(logfile, "ab") as filep:
                    filep.write(b"tick\n")
                return True
            return False

        with patch('udocker.supervisor.is_running',
                   side_effect=fake_running), \
                patch('udocker.supervisor._write_bytes',
                      side_effect=written.append):
            status = supervisor.attach(self.container_dir, no_stdin=True)
        self.assertEqual(status, 7)
        self.assertEqual(b"".join(written), b"tick\n")
        self.assertEqual(supervisor.attach(self.container_dir, no_stdin=True,
                                           detach_keys="bogus,keys"), 1)

    def test_19_interactive_argv(self):
        """Test19 -i in any spelling enables the stdin channel"""
        for argv in (["run", "-i", "CID"], ["run", "--interactive", "CID"],
                     ["run", "-it", "CID"], ["run", "-dit", "CID"]):
            self.assertTrue(supervisor._interactive_argv(argv), argv)
        for argv in (["run", "CID"], ["run", "-t", "CID"],
                     ["run", "--name=i", "CID"]):
            self.assertFalse(supervisor._interactive_argv(argv), argv)

    def test_20_stopped_exit_code(self):
        """Test20 attach exit code for containers stopped without a code"""
        self.assertEqual(supervisor._stopped_exit_code(
            {"status": "exited", "exitcode": 7}), 7)
        self.assertEqual(supervisor._stopped_exit_code(
            {"status": "interrupted"}, "SIGINT"), 130)
        self.assertEqual(supervisor._stopped_exit_code(
            {"status": "interrupted"}), 130)
        self.assertEqual(supervisor._stopped_exit_code(
            {"status": "exited"}, "SIGTERM"), 143)
        self.assertEqual(supervisor._stopped_exit_code({"status": "exited"}),
                         1)

    @patch('udocker.supervisor.sys.stdout')
    def test_attach_resize(self, mock_stdout):
        """Test attach publishes this terminal size for the container pty"""
        (master, slave) = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 40, 120, 0, 0))
        mock_stdout.fileno.return_value = slave
        self.assertEqual(supervisor.terminal_size(), (120, 40))
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        self.assertEqual(supervisor.write_resize(directory), "120x40")
        with open(supervisor.resize_path(directory)) as filep:
            self.assertEqual(filep.read(), "120x40")
        self.assertEqual(supervisor.write_resize(directory, "120x40"),
                         "120x40")

    def test_relay_winsize(self):
        """Test the pty relay applies the resize channel"""
        (master, slave) = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        engine = ExecutionEngineCommon(Mock(), Mock())
        state = {"host": None, "path": "", "stamp": None}
        engine._relay_winsize(master, state)
        packed = fcntl.ioctl(master, termios.TIOCGWINSZ,
                             struct.pack("HHHH", 0, 0, 0, 0))
        self.assertEqual(struct.unpack("HHHH", packed)[:2], (0, 0))
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        state["path"] = os.path.join(directory, "resize")
        with open(state["path"], "w") as filep:
            filep.write("132x43")
        os.utime(state["path"], (1, 1))
        engine._relay_winsize(master, state)
        packed = fcntl.ioctl(master, termios.TIOCGWINSZ,
                             struct.pack("HHHH", 0, 0, 0, 0))
        (rows, columns, dummy, dummy2) = struct.unpack("HHHH", packed)
        self.assertEqual((columns, rows), (132, 43))
        # an unchanged stamp is not applied twice
        engine._relay_winsize(master, state)
        self.assertEqual(state["stamp"][1], len("132x43"))


if __name__ == '__main__':
    main()

if __name__ == '__main__':
    main()

"""Tests for OPEService's worker threads: the startup race, crash logging,
the watchdog, heartbeat, stall detection, shutdown, and logger reliability.

Run from the repo root with the build venv:
  venv\\Scripts\\python.exe -m unittest discover -s opeService\\tests -v

Nothing here touches an installed OPEService: logs go to a temp folder, the
registry and Security event log are faked, and no mgmt.exe command is run.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
SERVICE_DIR = os.path.join(REPO_ROOT, "opeService")
HARNESS = os.path.join(HERE, "run_service_harness.py")

for path in (REPO_ROOT, SERVICE_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

# win32traceutil would send stdout/stderr to the win32trace channel.
sys.modules.setdefault("win32traceutil", types.ModuleType("win32traceutil"))

LOG_DIR = tempfile.mkdtemp(prefix="opeservice-tests-")
from common import util  # noqa: E402
util.LOG_FOLDER = LOG_DIR

import win32serviceutil  # noqa: E402
from common import color  # noqa: E402
from mgmt.mgmt_EventLog import EventLog  # noqa: E402
from mgmt.mgmt_RegistrySettings import RegistrySettings  # noqa: E402
from mgmt.mgmt_UserAccounts import UserAccounts  # noqa: E402

import OPEService as svc_module  # noqa: E402

OPEService = svc_module.OPEService
LOG_FILE = os.path.join(LOG_DIR, "ope-service.log")

_REAL_STDOUT = sys.stdout


def setUpModule():
    # p() echoes everything to stdout - keep the test output readable.
    sys.stdout = io.StringIO()


def tearDownModule():
    sys.stdout = _REAL_STDOUT
    # clear the event log queue before Python exits.
    with svc_module.LOGGER._queue_lock:
        svc_module.LOGGER.log_messages_win.clear()
    import logging
    logging.shutdown()
    shutil.rmtree(LOG_DIR, ignore_errors=True)


def wait_for(predicate, timeout=5.0, interval=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class FakeRegistry:
    def __init__(self):
        self.store = {}

    def get_reg_value(self, root="", app="", subkey="", value_name="", default="", value_type=""):
        return self.store.get(value_name, default)

    def set_reg_value(self, root="", app="", subkey="", value_name="", value="", value_type=""):
        self.store[value_name] = value
        return True

    def reset_timer(self, timer_name="default_timer"):
        self.store[timer_name] = time.time()
        return True


class FakeEvent:
    def __init__(self, string_inserts, event_id=4624):
        self.TimeGenerated = None
        self.SourceName = "Microsoft-Windows-Security-Auditing"
        self.EventID = event_id
        self.EventType = 0
        self.RecordNumber = 1
        self.Sid = None
        self.StringInserts = string_inserts
        self.EventCategory = 0
        self.ComputerName = "TEST"
        self.Data = None


def logon_inserts(logon_type="2", user="student1"):
    inserts = ["S-1-5-18", "SYSTEM", "NT AUTHORITY", "0x3e7", "S-1-5-21-1", user,
               "DOMAIN", "0x1234", logon_type, "User32", "Negotiate", "TEST", "{0}",
               "-", "-", "0", "0x1", "C:\\Windows\\System32\\svchost.exe", "127.0.0.1", "0"]
    assert len(inserts) == 20
    return inserts


class ServiceTestCase(unittest.TestCase):
    """Base: isolated OPEService instances with fake registry, event log and commands."""

    def setUp(self):
        self._reset_class_state()
        self.fake_reg = FakeRegistry()
        self.events_to_return = []
        self.processed_logons = []
        self.windows_event_log = []

        patches = [
            # Real ServiceFramework.__init__ registers with the SCM; not possible in a test.
            mock.patch.object(win32serviceutil.ServiceFramework, "__init__", self._fake_framework_init),
            mock.patch.object(RegistrySettings, "get_reg_value", staticmethod(self.fake_reg.get_reg_value)),
            mock.patch.object(RegistrySettings, "set_reg_value", staticmethod(self.fake_reg.set_reg_value)),
            mock.patch.object(RegistrySettings, "reset_timer", staticmethod(self.fake_reg.reset_timer)),
            mock.patch.object(UserAccounts, "ProcessLogonEvent", staticmethod(self.processed_logons.append)),
            mock.patch.object(svc_module.win32evtlog, "OpenEventLog", lambda server, logtype: object()),
            mock.patch.object(svc_module.win32evtlog, "ReadEventLog", self._read_event_log),
            mock.patch.object(svc_module.win32evtlog, "CloseEventLog", lambda handle: None),
            mock.patch.object(svc_module.servicemanager, "LogErrorMsg", self.windows_event_log.append),
            mock.patch.object(svc_module.LOGGER, "flush_win_logs", lambda *a, **k: True),
            mock.patch.dict(OPEService._COMMANDS_TO_RUN, self._harmless_commands(), clear=True),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        self.instances = []
        self.log_start = os.path.getsize(LOG_FILE) if os.path.exists(LOG_FILE) else 0

    def tearDown(self):
        for inst in self.instances:
            inst.isAlive = False
        for handle_name, _, _ in OPEService._WORKER_THREADS:
            t = getattr(OPEService, handle_name)
            if t is not None:
                t.join(3)
        self._reset_class_state()

    @staticmethod
    def _fake_framework_init(self, args):
        self.ssh = None
        self.checkPoint = 0

    def _read_event_log(self, handle, flags, offset):
        events, self.events_to_return = self.events_to_return, []
        return events

    @staticmethod
    def _harmless_commands():
        # Same shape as the real table, but no mgmt.exe: a counter and a no-op.
        return {
            "count_me": {"cmd": lambda: True, "timer": -1},
            "reload_settings": {"cmd": lambda: True, "timer": -1},
        }

    @staticmethod
    def _reset_class_state():
        OPEService._svc_instance = None
        OPEService._COMMAND_QUEUE_THREAD = None
        OPEService._MONITOR_LOGIN_THREAD = None
        OPEService._COMMAND_QUEUE.clear()
        OPEService._COMMAND_NEXT_RUN_TIMES.clear()
        OPEService._LAST_THREAD_RESTART = {}
        OPEService._THREAD_RESTART_COUNTS = {}
        OPEService._COMMAND_QUEUE_LAST_ACTIVITY = None
        OPEService._COMMAND_QUEUE_LAST_COMMAND = None
        OPEService._LAST_STALL_WARNING = None

    def new_service(self):
        inst = OPEService(["OPEService"])
        self.instances.append(inst)
        return inst

    def log_text(self):
        for h in svc_module.LOGGER.logger.handlers:
            h.flush()
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            f.seek(self.log_start)
            return f.read()

    def wait_for_log(self, text, timeout=5.0):
        return wait_for(lambda: text in self.log_text(), timeout)


class StartupRaceTests(ServiceTestCase):

    def test_isalive_and_stop_event_exist_before_any_thread_starts(self):
        seen = []
        real_start = threading.Thread.start

        def recording_start(thread):
            inst = OPEService._svc_instance
            seen.append((thread.name, inst.__dict__.get("isAlive"), "hWaitStop" in inst.__dict__))
            real_start(thread)

        with mock.patch.object(threading.Thread, "start", recording_start):
            self.new_service()

        self.assertEqual(sorted(name for name, _, _ in seen),
                         ["MonitorLoginThread", "OPECommandQueueThread"])
        for name, is_alive, has_stop_event in seen:
            self.assertIs(is_alive, True, name + " started before isAlive was set")
            self.assertTrue(has_stop_event, name + " started before hWaitStop was set")

    def test_thread_handles_are_saved_and_alive(self):
        self.new_service()
        self.assertIsNotNone(OPEService._COMMAND_QUEUE_THREAD)
        self.assertIsNotNone(OPEService._MONITOR_LOGIN_THREAD)
        self.assertTrue(OPEService._COMMAND_QUEUE_THREAD.is_alive())
        self.assertTrue(OPEService._MONITOR_LOGIN_THREAD.is_alive())

    def test_slow_init_no_longer_kills_worker(self):
        # The bug report's repro: a delay where __init__ used to set isAlive.
        real = svc_module.socket.setdefaulttimeout

        def slow(value):
            time.sleep(1)
            real(value)

        with mock.patch.object(svc_module.socket, "setdefaulttimeout", slow):
            self.new_service()

        self.assertTrue(self.wait_for_log("Command queue heartbeat"))
        self.assertTrue(OPEService._COMMAND_QUEUE_THREAD.is_alive())
        self.assertTrue(OPEService._MONITOR_LOGIN_THREAD.is_alive())
        text = self.log_text()
        self.assertNotIn("has no attribute 'isAlive'", text)
        self.assertNotIn("crashed", text)

    def test_worker_runs_queued_commands(self):
        ran = threading.Event()
        OPEService._COMMANDS_TO_RUN["count_me"]["cmd"] = ran.set
        inst = self.new_service()
        inst.run_command("count_me", force_run=True)
        self.assertTrue(ran.wait(5), "queued command never ran")
        self.assertTrue(self.wait_for_log("Running command (function): count_me"))

    def test_existing_live_thread_is_not_duplicated(self):
        self.new_service()
        first = OPEService._COMMAND_QUEUE_THREAD
        OPEService._svc_instance = None
        self.new_service()
        self.assertIs(OPEService._COMMAND_QUEUE_THREAD, first)


class CrashVisibilityTests(ServiceTestCase):

    def _crash_worker_once(self):
        # Raise from time.sleep() in the worker - outside the loop's inner try/except,
        # i.e. the kind of failure that used to kill the thread silently.
        real_time = time
        crashed = threading.Event()

        class CrashingTime(types.ModuleType):
            def __getattr__(self, name):
                return getattr(real_time, name)

            def sleep(self, secs):
                if threading.current_thread().name == "OPECommandQueueThread" and not crashed.is_set():
                    crashed.set()
                    raise RuntimeError("injected worker crash")
                return real_time.sleep(secs)

        patcher = mock.patch.object(svc_module, "time", CrashingTime("time"))
        patcher.start()
        self.addCleanup(patcher.stop)
        return crashed

    def test_worker_crash_is_logged_with_traceback(self):
        crashed = self._crash_worker_once()
        self.new_service()
        self.assertTrue(crashed.wait(5))
        self.assertTrue(wait_for(lambda: not OPEService._COMMAND_QUEUE_THREAD.is_alive()))
        text = self.log_text()
        self.assertIn("Command queue thread crashed", text)
        self.assertIn("RuntimeError: injected worker crash", text)
        self.assertIn("Traceback (most recent call last)", text)
        self.assertIn("Command queue thread exiting after crash", text)
        self.assertTrue(any("Command queue thread crashed" in m for m in self.windows_event_log))

    def test_watchdog_restarts_dead_worker_with_rate_limit(self):
        crashed = self._crash_worker_once()
        inst = self.new_service()
        self.assertTrue(crashed.wait(5))
        dead = OPEService._COMMAND_QUEUE_THREAD
        self.assertTrue(wait_for(lambda: not dead.is_alive()))

        inst.ensure_worker_threads()
        restarted = OPEService._COMMAND_QUEUE_THREAD
        self.assertIsNot(restarted, dead)
        self.assertTrue(restarted.is_alive())
        self.assertIn("OPECommandQueueThread is not running - restarting it (restart #1", self.log_text())
        self.assertEqual(OPEService._THREAD_RESTART_COUNTS["OPECommandQueueThread"], 1)

        # Restarted worker really works again.
        ran = threading.Event()
        OPEService._COMMANDS_TO_RUN["count_me"]["cmd"] = ran.set
        inst.run_command("count_me", force_run=True)
        self.assertTrue(ran.wait(5))

        # Inside the rate limit window, a dead thread is not restarted again.
        restarted_handle = mock.Mock()
        restarted_handle.is_alive.return_value = False
        OPEService._COMMAND_QUEUE_THREAD = restarted_handle
        with mock.patch.object(inst, "start_worker_thread") as start:
            inst.ensure_worker_threads()
            start.assert_not_called()
            # Once the window has passed, it is.
            OPEService._LAST_THREAD_RESTART["OPECommandQueueThread"] -= \
                OPEService._THREAD_RESTART_MIN_INTERVAL_SEC + 1
            inst.ensure_worker_threads()
            start.assert_called_once_with("_COMMAND_QUEUE_THREAD", "OPECommandQueueThread",
                                          "command_queue_thread")
        OPEService._COMMAND_QUEUE_THREAD = restarted
        self.assertEqual(OPEService._THREAD_RESTART_COUNTS["OPECommandQueueThread"], 2)

    def test_first_restart_is_immediate_even_right_after_boot(self):
        # time.monotonic() can be small just after boot; the first restart must not wait.
        inst = self.new_service()
        real_thread = OPEService._COMMAND_QUEUE_THREAD
        OPEService._COMMAND_QUEUE_THREAD = None
        just_booted = types.SimpleNamespace(monotonic=lambda: 5.0, time=time.time, sleep=time.sleep)
        try:
            with mock.patch.object(svc_module, "time", just_booted), \
                    mock.patch.object(inst, "start_worker_thread") as start:
                inst.ensure_worker_threads()
        finally:
            OPEService._COMMAND_QUEUE_THREAD = real_thread
        start.assert_called_once()

    def test_watchdog_ignores_threads_that_stopped_for_shutdown(self):
        inst = self.new_service()
        inst.isAlive = False
        OPEService._COMMAND_QUEUE_THREAD.join(3)
        OPEService._MONITOR_LOGIN_THREAD.join(3)
        with mock.patch.object(inst, "start_worker_thread") as start:
            inst.ensure_worker_threads()
        start.assert_not_called()
        text = self.log_text()
        self.assertNotIn("is not running", text)
        self.assertNotIn("exited unexpectedly", text)
        self.assertIn("Command queue thread exiting...", text)
        self.assertIn("Monitor login thread exiting...", text)

    def test_unexpected_clean_exit_is_reported(self):
        inst = self.new_service()
        inst.log_thread_exit("Command queue thread", crashed=False)
        self.assertIn("Command queue thread exited unexpectedly while the service is running",
                      self.log_text())

    def test_login_monitor_open_failure_is_logged_and_restarted(self):
        def denied(server, logtype):
            raise RuntimeError("OpenEventLog access denied")

        with mock.patch.object(svc_module.win32evtlog, "OpenEventLog", denied):
            inst = self.new_service()
            self.assertTrue(wait_for(lambda: not OPEService._MONITOR_LOGIN_THREAD.is_alive()))
        text = self.log_text()
        self.assertIn("Monitor login thread crashed", text)
        self.assertIn("OpenEventLog access denied", text)

        inst.ensure_worker_threads()
        self.assertTrue(OPEService._MONITOR_LOGIN_THREAD.is_alive())
        self.assertIn("MonitorLoginThread is not running - restarting it", self.log_text())

    def test_unhandled_exception_in_any_thread_reaches_the_log(self):
        self.assertIs(threading.excepthook, svc_module._log_unhandled_thread_exception)

        def boom():
            raise ValueError("escaped exception")

        with mock.patch.object(threading, "__excepthook__"):  # keep stderr quiet
            t = threading.Thread(target=boom, name="SomeOtherThread")
            t.start()
            t.join()
        text = self.log_text()
        self.assertIn("Unhandled exception in thread SomeOtherThread", text)
        self.assertIn("ValueError: escaped exception", text)

    def test_excepthook_still_forwards_to_default_hook(self):
        with mock.patch.object(threading, "__excepthook__") as default_hook:
            t = threading.Thread(target=lambda: 1 / 0, name="ForwardThread")
            t.start()
            t.join()
        default_hook.assert_called_once()

    def test_log_critical_writes_file_log_and_windows_event_log(self):
        svc_module.log_critical("critical test message")
        self.assertIn("critical test message", self.log_text())
        self.assertIn("ERROR", self.log_text())
        self.assertEqual(self.windows_event_log, ["OPEService: critical test message"])

    def test_log_critical_survives_windows_event_log_failure(self):
        with mock.patch.object(svc_module.servicemanager, "LogErrorMsg",
                               side_effect=Exception("event log unavailable")):
            svc_module.log_critical("still logged")
        text = self.log_text()
        self.assertIn("still logged", text)
        self.assertIn("event log unavailable", text)


class HeartbeatAndStallTests(ServiceTestCase):

    def test_first_heartbeat_is_logged_from_inside_the_loop(self):
        self.new_service()
        self.assertTrue(self.wait_for_log("Command queue heartbeat: 0 commands run since the last heartbeat, 0 queued"))
        self.assertIsNotNone(OPEService._COMMAND_QUEUE_LAST_ACTIVITY)

    def test_heartbeat_counts_commands_and_shows_pause(self):
        with mock.patch.object(OPEService, "_HEARTBEAT_INTERVAL_SEC", 0.6):
            inst = self.new_service()
            self.assertTrue(self.wait_for_log("Command queue heartbeat"))
            inst.run_command("count_me", force_run=True)
            self.assertTrue(self.wait_for_log("Command queue heartbeat: 1 commands run"))
            self.fake_reg.store["upgrade_started"] = time.time()
            self.assertTrue(self.wait_for_log("paused waiting for upgrade"))

    def test_stalled_worker_is_reported_once_per_interval(self):
        inst = self.new_service()
        self.assertTrue(wait_for(lambda: OPEService._COMMAND_QUEUE_LAST_ACTIVITY is not None))
        alive = mock.Mock()
        alive.is_alive.return_value = True
        real_thread = OPEService._COMMAND_QUEUE_THREAD
        OPEService._COMMAND_QUEUE_THREAD = alive
        try:
            OPEService._COMMAND_QUEUE_LAST_COMMAND = "screen_shot"
            # Not stalled yet.
            OPEService._COMMAND_QUEUE_LAST_ACTIVITY = time.monotonic()
            inst.check_command_queue_progress()
            self.assertNotIn("has not made progress", self.log_text())

            with mock.patch.object(OPEService, "_COMMAND_QUEUE_LAST_ACTIVITY",
                                   time.monotonic() - OPEService._COMMAND_QUEUE_STALL_SEC - 5):
                inst.check_command_queue_progress()
                inst.check_command_queue_progress()
            text = self.log_text()
            self.assertEqual(text.count("Command queue thread has not made progress"), 1)
            self.assertIn("Last command started: screen_shot", text)
        finally:
            OPEService._COMMAND_QUEUE_THREAD = real_thread

    def test_stall_threshold_is_longer_than_command_timeout(self):
        self.assertGreater(OPEService._COMMAND_QUEUE_STALL_SEC, OPEService._COMMAND_TIMEOUT_SEC)


class LoginMonitorTests(ServiceTestCase):

    def test_event_without_inserts_does_not_drop_the_rest_of_the_batch(self):
        self.events_to_return = [FakeEvent(None), FakeEvent(logon_inserts("2", "student1"))]
        self.new_service()
        self.assertTrue(wait_for(lambda: len(self.processed_logons) == 1))
        self.assertEqual(self.processed_logons[0]["TargetUserName"], "student1")
        self.assertNotIn("An error occurred trying to check for login events", self.log_text())

    def test_service_logons_are_ignored(self):
        self.events_to_return = [FakeEvent(logon_inserts("5", "svc")),
                                 FakeEvent(logon_inserts("7", "student2"))]
        self.new_service()
        self.assertTrue(wait_for(lambda: len(self.processed_logons) == 1))
        self.assertEqual(self.processed_logons[0]["TargetUserName"], "student2")


class ShutdownTests(ServiceTestCase):

    def test_svcdorun_stops_cleanly_and_joins_threads(self):
        inst = self.new_service()
        with mock.patch.object(inst, "ReportServiceStatus"), \
                mock.patch.object(inst, "ListenForDeviceEvents"), \
                mock.patch.object(svc_module.servicemanager, "LogMsg"):
            runner = threading.Thread(target=inst.SvcDoRun, name="SvcDoRunTest")
            runner.start()
            self.assertTrue(self.wait_for_log("Command queue heartbeat"))
            inst.SvcStop()
            runner.join(10)

        self.assertFalse(runner.is_alive(), "SvcDoRun did not return after SvcStop")
        self.assertFalse(OPEService._COMMAND_QUEUE_THREAD.is_alive())
        self.assertFalse(OPEService._MONITOR_LOGIN_THREAD.is_alive())
        text = self.log_text()
        self.assertIn("OPEService Fully Stopped", text)
        self.assertNotIn("has no attribute 'stop'", text)
        self.assertNotIn("Unknown exception when shutting down threads", text)
        self.assertNotIn("is not running - restarting", text)
        self.assertNotIn("exited unexpectedly", text)
        self.assertNotIn(" ERROR ", text)

    def test_shutdown_does_not_wait_forever_on_a_busy_thread(self):
        inst = self.new_service()
        busy = mock.Mock()
        busy.name = "OPECommandQueueThread"
        busy.is_alive.return_value = True

        def stopped_main():
            inst.isAlive = False

        with mock.patch.object(inst, "ReportServiceStatus"), \
                mock.patch.object(inst, "ListenForDeviceEvents"), \
                mock.patch.object(inst, "main", stopped_main), \
                mock.patch.object(svc_module.servicemanager, "LogMsg"), \
                mock.patch.object(OPEService, "_COMMAND_QUEUE_THREAD", busy):
            inst.SvcDoRun()
        busy.join.assert_called_once_with(3)
        text = self.log_text()
        self.assertIn("Thread hasn't exited yet (OPECommandQueueThread)", text)
        self.assertIn("OPEService Fully Stopped", text)


class LoggerReliabilityTests(unittest.TestCase):

    def test_p_still_logs_to_file_when_console_is_unavailable(self):
        marker = "console-unavailable-" + str(time.time())
        saved = sys.stdout
        sys.stdout = None
        try:
            color.p(marker, log_level=1)
        finally:
            sys.stdout = saved
        for h in svc_module.LOGGER.logger.handlers:
            h.flush()
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            self.assertIn(marker, f.read())

    def test_concurrent_log_event_never_drops_or_duplicates_messages(self):
        logger = EventLog.get_current_instance()
        threads_count, per_thread = 8, 400
        marker = "concurrency-" + str(time.time()) + "-"
        start = threading.Barrier(threads_count)

        def writer(n):
            start.wait()
            for i in range(per_thread):
                logger.log_event(marker + str(n) + "-" + str(i), log_level=1)

        # Switch threads as often as possible to make interleaving likely.
        old_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            workers = [threading.Thread(target=writer, args=(n,)) for n in range(threads_count)]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
        finally:
            sys.setswitchinterval(old_interval)

        for h in logger.logger.handlers:
            h.flush()
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = [line for line in f.read().splitlines() if marker in line]
        expected = {marker + str(n) + "-" + str(i) for n in range(threads_count) for i in range(per_thread)}
        got = [line.split(" INFO    ", 1)[1] for line in lines]
        self.assertEqual(len(got), len(expected), "messages were dropped or duplicated")
        self.assertEqual(set(got), expected)


class ServiceHarnessIntegrationTests(unittest.TestCase):
    """Run the real service class in pywin32 debug mode (same path as `OPEService.exe debug`)."""

    def run_harness(self, *args):
        proc = subprocess.run([sys.executable, HARNESS] + list(args), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=180)
        lines = [l for l in proc.stdout.splitlines() if l.startswith("HARNESS_RESULT ")]
        self.assertTrue(lines, "harness produced no result\nSTDOUT:\n" + proc.stdout[-4000:] +
                        "\nSTDERR:\n" + proc.stderr[-4000:])
        return json.loads(lines[-1][len("HARNESS_RESULT "):])

    def assert_healthy_run(self, r):
        self.assertIsNone(r["run_error"])
        self.assertGreater(r["running_command"], 0, "no command ran")
        self.assertEqual(r["attribute_error_isalive_in_log"], 0)
        self.assertEqual(r["attribute_error_isalive_in_stderr"], 0)
        self.assertEqual(r["thread_stop_attribute_error"], 0)
        self.assertGreaterEqual(r["heartbeat_logged"], 1)
        self.assertEqual(r["fully_stopped"], 1)

    def test_normal_start(self):
        r = self.run_harness("--seconds", "5")
        self.assert_healthy_run(r)
        self.assertEqual(r["exception_in_thread_in_stderr"], 0)
        self.assertEqual(r["error_lines"], 0)

    def test_forced_startup_race(self):
        r = self.run_harness("--seconds", "6", "--force-race")
        self.assert_healthy_run(r)
        self.assertEqual(r["exception_in_thread_in_stderr"], 0)
        self.assertEqual(r["error_lines"], 0)

    def test_worker_crash_is_logged_and_worker_comes_back(self):
        r = self.run_harness("--seconds", "10", "--crash-worker-at", "3", "--restart-interval", "2")
        self.assertIsNone(r["run_error"])
        self.assertEqual(r["injected_crashes"], 1)
        self.assertEqual(r["thread_crash_logged"], 1)
        self.assertEqual(r["thread_restart_logged"], 1)
        self.assertGreater(r["running_command_after_first_restart"], 0,
                           "no command ran after the watchdog restarted the worker")
        self.assertEqual(r["fully_stopped"], 1)

    def test_repeatedly_crashing_worker_is_rate_limited(self):
        r = self.run_harness("--seconds", "9", "--crash-worker-at", "2", "--crash-worker-every",
                             "--restart-interval", "3")
        self.assertIsNone(r["run_error"])
        # One immediate restart, then at most one per 3 seconds over ~9 seconds.
        self.assertGreaterEqual(r["thread_restart_logged"], 2)
        self.assertLessEqual(r["thread_restart_logged"], 4)
        self.assertEqual(r["fully_stopped"], 1)


if __name__ == "__main__":
    unittest.main()

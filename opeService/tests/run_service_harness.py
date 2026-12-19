"""Run the real OPEService class in pywin32 debug mode, isolated from the machine,
and report whether the command queue worker actually ran commands.

This drives the same code path as `OPEService.exe debug`: the real
ServiceFramework constructor, SvcRun/SvcDoRun, the main loop, the worker
threads and the shutdown join. It is safe to run on a machine that has
OPEService installed:
  - logs go to a fresh temp folder, not C:\\ProgramData\\ope\\tmp\\log
  - every mgmt.exe command is replaced with `cmd /c echo ...`
  - registry reads/writes go to an in-memory dict
  - the Security event log is faked (unless --real-security-log)
  - login events are never processed
The installed service is not touched.

Usage (from the repo root, with the build venv):
  venv\\Scripts\\python.exe opeService\\tests\\run_service_harness.py [options]

Options:
  --service-file PATH    OPEService.py to load (default: the one in this repo).
                         Use `git show main:opeService/OPEService.py > old.py`
                         to compare against another revision.
  --seconds N            How long to run the service before stopping it (default 8).
  --force-race           Sleep 1s inside socket.setdefaulttimeout(), which the
                         original __init__ calls right before `self.isAlive = True`.
                         This reproduces the startup race every time.
  --crash-worker-at N    Raise an exception from the worker's N-th time.sleep()
                         call, outside the loop's inner try/except, to simulate
                         an unexpected worker crash. Only the first crash fires.
  --crash-worker-every   With --crash-worker-at, crash on every N-th sleep instead
                         of only once (simulates a worker that keeps crashing).
  --restart-interval N   Override OPEService._THREAD_RESTART_MIN_INTERVAL_SEC.
  --real-security-log    Use the real Security event log in the login monitor
                         (needs admin; login events are still not processed).
  --resume-at N          Send a "resumed from sleep" power event through the
                         service control handler N seconds after start. The
                         device event debounce is shortened to 1 second so the
                         resulting device_event command runs during the run.

The last line printed is `HARNESS_RESULT {json}` with counts taken from the
service log, plus anything that reached stderr (where unhandled thread
exceptions go when nothing else catches them).
"""
import argparse
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
DEFAULT_SERVICE_FILE = os.path.join(REPO_ROOT, "opeService", "OPEService.py")


class _TeeStderr(io.TextIOBase):
    def __init__(self, real):
        self.real = real
        self.captured = []
        self._lock = threading.Lock()

    def write(self, s):
        with self._lock:
            self.captured.append(s)
        try:
            self.real.write(s)
        except Exception:
            pass
        return len(s)

    def flush(self):
        try:
            self.real.flush()
        except Exception:
            pass

    def text(self):
        with self._lock:
            return "".join(self.captured)


class _CrashingTime(types.ModuleType):
    """Proxy for the `time` module that makes time.sleep() raise inside the worker."""

    def __init__(self, real_time, crash_at, every):
        super().__init__("time")
        self._real = real_time
        self._crash_at = crash_at
        self._every = every
        self._worker_sleeps = 0
        self.crashes = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def sleep(self, secs):
        if threading.current_thread().name == "OPECommandQueueThread":
            self._worker_sleeps += 1
            due = (self._worker_sleeps % self._crash_at == 0) if self._every \
                else (self._worker_sleeps == self._crash_at and self.crashes == 0)
            if due:
                self.crashes += 1
                raise RuntimeError("HARNESS injected worker crash #" + str(self.crashes))
        return self._real.sleep(secs)


def _install_fake_registry(registry_cls):
    store = {}

    def get_reg_value(root="", app="", subkey="", value_name="", default="", value_type=""):
        return store.get((app, subkey, value_name), default)

    def set_reg_value(root="", app="", subkey="", value_name="", value="", value_type=""):
        store[(app, subkey, value_name)] = value
        return True

    def reset_timer(timer_name="default_timer"):
        store[("", "", timer_name)] = time.time()
        return True

    registry_cls.get_reg_value = staticmethod(get_reg_value)
    registry_cls.set_reg_value = staticmethod(set_reg_value)
    registry_cls.reset_timer = staticmethod(reset_timer)


def _install_fake_security_log(win32evtlog):
    win32evtlog.OpenEventLog = lambda server, logtype: object()
    win32evtlog.ReadEventLog = lambda handle, flags, offset: []
    win32evtlog.CloseEventLog = lambda handle: None
    win32evtlog.GetNumberOfEventLogRecords = lambda handle: 0
    win32evtlog.GetOldestEventLogRecord = lambda handle: 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--service-file", default=DEFAULT_SERVICE_FILE)
    ap.add_argument("--seconds", type=float, default=8)
    ap.add_argument("--force-race", action="store_true")
    ap.add_argument("--crash-worker-at", type=int, default=0)
    ap.add_argument("--crash-worker-every", action="store_true")
    ap.add_argument("--restart-interval", type=float, default=None)
    ap.add_argument("--real-security-log", action="store_true")
    ap.add_argument("--keep-logs", action="store_true")
    ap.add_argument("--resume-at", type=float, default=None)
    args = ap.parse_args()

    tee = _TeeStderr(sys.stderr)
    sys.stderr = tee

    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)

    # win32traceutil would send stdout/stderr to the win32trace channel.
    sys.modules["win32traceutil"] = types.ModuleType("win32traceutil")

    log_dir = tempfile.mkdtemp(prefix="opeservice-harness-")
    from common import util
    util.LOG_FOLDER = log_dir

    from mgmt.mgmt_RegistrySettings import RegistrySettings
    from mgmt.mgmt_UserAccounts import UserAccounts
    import win32evtlog
    import win32serviceutil

    _install_fake_registry(RegistrySettings)
    UserAccounts.ProcessLogonEvent = staticmethod(lambda event_info: True)
    if not args.real_security_log:
        _install_fake_security_log(win32evtlog)

    spec = importlib.util.spec_from_file_location("OPEService", args.service_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["OPEService"] = mod
    spec.loader.exec_module(mod)
    svc_cls = mod.OPEService

    for name, cmd_spec in svc_cls._COMMANDS_TO_RUN.items():
        if isinstance(cmd_spec["cmd"], str):
            cmd_spec["cmd"] = "cmd /c echo harness-" + name

    if args.restart_interval is not None:
        svc_cls._THREAD_RESTART_MIN_INTERVAL_SEC = args.restart_interval

    crashing_time = None
    if args.crash_worker_at > 0:
        crashing_time = _CrashingTime(time, args.crash_worker_at, args.crash_worker_every)
        mod.time = crashing_time

    import socket
    real_setdefaulttimeout = socket.setdefaulttimeout
    if args.force_race:
        def slow_setdefaulttimeout(value):
            time.sleep(1)
            real_setdefaulttimeout(value)
        socket.setdefaulttimeout = slow_setdefaulttimeout

    def stop_service():
        inst = svc_cls._svc_instance
        if inst is not None:
            inst.SvcStop()

    stopper = threading.Timer(args.seconds, stop_service)
    stopper.daemon = True
    stopper.start()

    control_errors = []
    if args.resume_at is not None:
        import win32con
        import win32service
        svc_cls._DEVICE_EVENT_DELAY = 1
        svc_cls._COMMANDS_TO_RUN["check_device_event_queue"]["timer"] = 1

        def send_resume():
            # Same call pywin32 makes when the SCM delivers a control.
            try:
                svc_cls._svc_instance.ServiceCtrlHandlerEx(
                    win32service.SERVICE_CONTROL_POWEREVENT,
                    win32con.PBT_APMRESUMEAUTOMATIC, None)
            except BaseException as ex:  # noqa: BLE001 - report everything
                control_errors.append(repr(ex))

        resumer = threading.Timer(args.resume_at, send_resume)
        resumer.daemon = True
        resumer.start()

    started = time.time()
    run_error = None
    try:
        win32serviceutil.DebugService(svc_cls, ["OPEService"])
    except BaseException as ex:  # noqa: BLE001 - report everything
        run_error = repr(ex)
    finally:
        socket.setdefaulttimeout = real_setdefaulttimeout
    elapsed = time.time() - started

    # Give daemon threads a moment to write their final lines.
    time.sleep(0.5)
    import logging
    for h in logging.getLogger().handlers:
        try:
            h.flush()
        except Exception:
            pass

    log_file = os.path.join(log_dir, "ope-service.log")
    log_text = ""
    if os.path.exists(log_file):
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            log_text = f.read()
    stderr_text = tee.text()

    def count(s):
        return log_text.count(s)

    restart_marker = "is not running - restarting it"
    first_restart = log_text.find(restart_marker)
    after_restart = log_text[first_restart:] if first_restart >= 0 else ""

    result = {
        "service_file": os.path.abspath(args.service_file),
        "elapsed_sec": round(elapsed, 2),
        "run_error": run_error,
        "log_file": log_file,
        "running_command": count("Running command"),
        "command_results": count("Command Results"),
        "queue_thread_running": count("Command queue thread running"),
        "login_thread_running": count("Monitor login thread running"),
        "unhandled_thread_exception_logged": count("Unhandled exception in thread"),
        "thread_crash_logged": count("thread crashed"),
        "thread_restart_logged": count(restart_marker),
        "running_command_after_first_restart": after_restart.count("Running command"),
        "thread_unexpected_exit_logged": count("exited unexpectedly"),
        "heartbeat_logged": count("Command queue heartbeat"),
        "attribute_error_isalive_in_log": count("has no attribute 'isAlive'"),
        "attribute_error_isalive_in_stderr": stderr_text.count("has no attribute 'isAlive'"),
        "exception_in_thread_in_stderr": stderr_text.count("Exception in thread"),
        "thread_stop_attribute_error": (log_text + stderr_text).count("has no attribute 'stop'"),
        "fully_stopped": count("OPEService Fully Stopped"),
        "injected_crashes": crashing_time.crashes if crashing_time else 0,
        "error_lines": sum(1 for line in log_text.splitlines() if " ERROR " in line),
        "control_errors": control_errors,
        "power_event_logged": count("A power event"),
        "device_event_run": count("Running command: device_event"),
    }

    if not args.keep_logs:
        logging.shutdown()
        shutil.rmtree(log_dir, ignore_errors=True)
        result["log_file"] = None

    sys.stdout.flush()
    print("HARNESS_RESULT " + json.dumps(result), flush=True)
    os._exit(0)


if __name__ == "__main__":
    main()

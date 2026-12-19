# OPEService

**The always-on guardian of an OPE student laptop.**

OPEService is a Windows service, running as `LocalSystem`, that keeps a credentialed
laptop locked down. It runs `mgmt.exe` tasks on a schedule and in response to Windows events, 
watches for student logins, and keeps an eye on its own health so a failure can't quietly turn security off.

```
Service name   OPEService
Binary         %PROGRAMDATA%\ope\Services\OPEService\OPEService.exe
Settings       HKLM\SOFTWARE\OPE\OPEService
Log            %PROGRAMDATA%\ope\tmp\log\ope-service.log
Source         opeService\OPEService.py
```

---

## How it works

```mermaid
flowchart LR
    SCM["Windows<br/>Service Control Manager"] -->|start / stop| Main
    SCM -->|USB, power,<br/>session events| Events["SvcOtherEx"]

    subgraph Service["OPEService process"]
        Main["Main loop<br/>every 250 ms"] -->|due jobs| Queue[("Command queue")]
        Events -->|debounced<br/>device event| Queue
        Queue --> Worker["Command queue<br/>thread"]
        Login["Login monitor<br/>thread"]
        Main -. watchdog .-> Worker
        Main -. watchdog .-> Login
    end

    Worker -->|"mgmt.exe &lt;command&gt;"| Mgmt["mgmt.exe"]
    Login -->|interactive logons| Accounts["UserAccounts"]
    Reg[("Registry<br/>settings")] -->|reload every 30 s| Main
```

There are three threads, each with one job:

| Thread | Responsibility |
| --- | --- |
| **Main loop** | Every 250 ms: checks the worker threads are healthy and queues any job that is due. It also waits for the stop signal. |
| **Command queue thread** | Takes jobs off the queue one at a time, in order, and runs them. `mgmt.exe` calls time out after 10 minutes. |
| **Login monitor thread** | Reads the Security event log for successful logons (event 4624) and passes interactive ones (logon types 2, 7, 10 and 11) to `UserAccounts.ProcessLogonEvent`. It only reads logons that happen after it starts, and reopens the log if it is cleared. |

Jobs run **one after another**, never in parallel, so two `mgmt.exe` tasks never fight over the same resource.

---

## Scheduled jobs

Every job is an entry in `_COMMANDS_TO_RUN`. A job is either an `mgmt.exe` command line
(`%mgmt%` is replaced with the real path) or a Python function inside the service.

| Job | What it does | Default interval | Registry setting |
| --- | --- | --- | --- |
| `ping_smc` | Checks the connection to the SMC server | 15 s | — |
| `log_out_all_students_if_not_locked` | Logs students out unless the machine is locked | 30 s | — |
| `scan_nics` | Disables network adapters that aren't on the approved list | 60 s | `scan_nics_timer` |
| `screen_shot` | Captures the logged-in user's screen | random, 30–300 s | `screen_shot_timer` |
| `set_default_ope_folder_permissions` | Resets permissions on `%PROGRAMDATA%\ope` | 1 h | `set_default_permissions_timer` |
| `set_default_ope_registry_permissions` | Resets permissions on the OPE registry keys | 1 h | `set_default_permissions_timer` |
| `reload_settings` | Re-reads the registry settings below *(internal)* | 30 s | `reload_settings_timer` |
| `check_device_event_queue` | Fires a pending device event once things are quiet *(internal)* | 30 s | — |
| `device_event` | Runs `mgmt.exe device_event`, which rescans NICs | on demand | — |

Every job except `device_event` runs once at startup. A timer can be:

- **a number of seconds**: repeat on that interval.
- **a range** such as `"30-300"`: repeat after a random interval in that range, so the timing can't be predicted.
- **`0`**: run once at startup only.
- **`-1`**: never run on a timer; only when something forces it.

---

## Responding to Windows events

| Event | Reaction |
| --- | --- |
| **USB device plugged in or removed** | Queues a `device_event` (see the debounce below). |
| **Resume from sleep** | Queues a `device_event` the same way, because hardware may have changed while the laptop was asleep. |
| **Other power events** (battery level, AC power, suspend) | Logged only. These are frequent on a laptop and don't need a rescan. |
| **Session logon / logoff** | Logged. Login handling is done by the login monitor thread. |

**Device events are debounced.** Plugging in one device can set off a burst of events, and
`device_event` itself can cause more. So an event only records that a rescan is needed. The
rescan runs once no new event has arrived for 10 seconds
(`_DEVICE_EVENT_DELAY`).

The service tells Windows it accepts stop, parameter-change, network-binding,
hardware-profile, power and session controls. It **can't be paused**, by design: a paused
security service is a disabled one.

---

## Built to keep running

A security service that dies silently is worse than one that never started. OPEService
watches itself:

- **Thread watchdog.** If the command queue thread or the login monitor thread dies, the main loop restarts it, at most once a minute per thread. Every restart is reported.
- **Stall detection.** If the command queue thread is alive but hasn't completed a pass of its loop in 15 minutes (longer than the 10-minute command timeout), that is reported too.
- **Heartbeat.** The command queue thread logs when it starts and every 10 minutes after that, for example `Command queue heartbeat: 42 commands run since the last heartbeat, 0 queued`. If those lines stop appearing, the thread has stopped.
- **Crashes are never silent.** Unhandled exceptions in any thread are written to `ope-service.log` with a full traceback and to the Windows **Application** event log (source `OPEService`).
- **Pausing for upgrades.** While an upgrade is running (`HKLM\SOFTWARE\OPE\upgrade_started` holds a timestamp), queued jobs are held back. If the upgrade takes more than 10 minutes, the service clears the flag and carries on.
- **Windows recovery.** `install_service.cmd` sets the service to start automatically, registers it for Safe Mode, and tells Windows to restart it after its first two failures and to reboot after a third.

---

## Configuration

Settings are read from `HKLM\SOFTWARE\OPE\OPEService` when the service starts and every
`reload_settings_timer` seconds after that, so **changes apply without a restart**. If a
value is missing, the default is used.

| Value | Type | Default | Meaning |
| --- | --- | --- | --- |
| `log_level` | `REG_DWORD` | `3` | How much to log. Higher is more detail (1 = critical only, 5–6 = debug). |
| `scan_nics_timer` | `REG_DWORD` | `60` | Seconds between NIC scans |
| `screen_shot_timer` | `REG_SZ` | `30-300` | Seconds between screenshots: a fixed number or a random `min-max` range |
| `set_default_permissions_timer` | `REG_DWORD` | `3600` | Seconds between folder and registry permission resets |
| `reload_settings_timer` | `REG_DWORD` | `30` | Seconds between settings reloads |

For example, to log more detail for a while:

```powershell
reg add HKLM\SOFTWARE\OPE\OPEService /v log_level /t REG_DWORD /d 5 /f
```

---

## Installing and operating

OPEService is installed by `credential.exe` during credentialing. To reinstall it by hand,
run `credential\bin\install_service.cmd` as administrator. The script stops and removes any
existing copy, copies in the new build, registers the service, sets up recovery and Safe
Mode, and starts it.

The executable also handles the standard pywin32 service commands (run as administrator):

```powershell
OPEService.exe install | remove | update    # register / unregister / re-register
OPEService.exe start | stop | restart       # control the installed service
OPEService.exe debug                        # run this build in the console instead of as a service
```

### Where to look

| What you want | Where |
| --- | --- |
| Full service log | `%PROGRAMDATA%\ope\tmp\log\ope-service.log` (rotated to `.log.1`) |
| Critical failures and service messages | Event Viewer → Windows Logs → **Application**, source `OPEService` |
| Live console output | `mgmt.exe show_trace` |

Signs of a healthy service: `***** OPEService running *****` at startup, then a
`Command queue heartbeat` line every 10 minutes and steady `Running command:` lines.

---

## Development

### Run from source

From the repository root, with the build virtual environment active and an administrator
shell:

```powershell
python -c "import sys; sys.path.insert(0, 'opeService'); import win32serviceutil, OPEService as s; win32serviceutil.DebugService(s.OPEService, ['OPEService'])"
```

Press Ctrl+C to stop. The console shows the service output, so you don't need
`mgmt.exe show_trace` for a run from source. The log file has the same messages.

Don't use `python opeService\OPEService.py debug`: from source, pywin32 hands `debug` to the
**installed** `OPEService.exe`, so it runs that build instead of your code.

> **Note:** Running from source does the real jobs on the real machine: it scans NICs, logs
> students out and resets permissions. Use the test harness below to try the service safely.

### Test

Run the tests before every build:

```powershell
python -m unittest discover -s opeService\tests -v
```

The tests are safe on a machine that has OPEService installed. Logs go to a temp folder, the
registry and Security event log are faked, and no `mgmt.exe` command runs. They cover:
- the startup race
- worker crashes and the watchdog
- heartbeats and stall detection
- shutdown
- login filtering
- service controls and power and device events, through pywin32's own dispatcher
- thread safety of the logger

`tests\run_service_harness.py` runs the real service class in pywin32 debug mode (the same
code path as `OPEService.exe debug`), isolated from the machine, and prints a JSON summary.
It's useful for reproducing problems by hand:

```powershell
python opeService\tests\run_service_harness.py --seconds 8                          # normal run
python opeService\tests\run_service_harness.py --force-race                         # replay the 26.7.30 startup race
python opeService\tests\run_service_harness.py --crash-worker-at 3                  # crash the worker; watch it come back
python opeService\tests\run_service_harness.py --resume-at 2                        # send a resume-from-sleep event
python opeService\tests\run_service_harness.py --service-file old\OPEService.py     # compare another revision
```

### Build

```powershell
python opeService\build_svc.py
```

This runs PyInstaller with the `common` and `mgmt` packages bundled in and writes the build to
`dist\OPEService\`.

### Adding a job

1. Add the command to `mgmt.exe` (see `mgmt\mgmt.py`).
2. Add an entry to `_COMMANDS_TO_RUN` in `OPEService.py`:
   ```python
   "my_new_job": {
       "cmd": "%mgmt% my_new_job",
       "timer": 300,        # seconds, "min-max", 0 = startup only, -1 = on demand
   },
   ```

   `timer` sets when the job runs: a number of seconds between runs, a `"min-max"` range for a random interval, `0` to run once at startup, or `-1` for on demand. An on-demand job never runs on a timer; the service runs it only when an event triggers it, such as `device_event` after a USB or sleep/resume event.


The job runs on the command queue thread, so keep it well under the 10-minute timeout.
Anything slow delays every job behind it.

---

## Files

```
opeService/
├── OPEService.py              The service
├── build_svc.py               PyInstaller build script
├── OPEService.spec            Generated PyInstaller spec
└── tests/
    ├── test_opeservice_threads.py
    └── run_service_harness.py
```

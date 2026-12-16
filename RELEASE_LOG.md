# Release Log

## 26.12.10.0
### OPEService:
- Fixed a startup race where the command queue thread could crash with `AttributeError: 'OPEService' object has no attribute 'isAlive'`, silently stopping screenshots, SMC pings, NIC scans, student logouts, permission resets, settings reloads and device events until the next service start. The login monitor thread had the same race
- Worker thread failures are now logged to `ope-service.log` with a full traceback and to the Windows Application event log, instead of only to the win32trace channel
- Added a watchdog to the main loop that restarts a dead command queue or login monitor thread (at most once a minute per thread) and reports a command queue thread that is stuck for more than 15 minutes
- The command queue thread logs a heartbeat on its first loop pass and every 10 minutes (`Command queue heartbeat: N commands run since the last heartbeat, M queued`), so the log shows whether it is alive
- Service shutdown now joins both worker threads; removed the call to `Thread.stop()`, which doesn't exist
- Login events with no string inserts are skipped instead of aborting the rest of that batch of events
- Added OPEService tests (`opeService\tests`)
### mgmt modules (via common module update):
- `EventLog` is now thread safe; log lines from concurrent threads could be dropped or duplicated
- `p()` still writes to the log file when console output fails (e.g. no stdout in a service)

## 26.7.30
### credential script and mgmt module (via common module update):
- Enhanced `check_adsi` to validate that the AD user's display name is not empty or whitespace before returning success

### mgmt modules:
- Added `delete_students_group` method to `UserAccounts` that deletes and recreates the students group to clear stale memberships
- Integrated students group deletion into `CredentialProcess` before reassigning default groups for the student account

## 26.4.1
### credential script:
- Replaced SMC server dependency with local Active Directory (ADSI) verification for student accounts
- Removed need for SMC URL, SMC admin username, and SMC admin password configuration
- Added `is_domain_joined` and `base_dn` as new required configuration keys in `credential_config.json`
- Student accounts on domain-joined laptops are now validated directly against Active Directory
- Auto-generates secure passwords for students on non-domain-joined (standalone) laptops
- Fixed crash when `approved_nics` registry value is empty or contains invalid JSON
- Improved debug mode: skips OPEService startup check when debug is enabled
### mgmt modules:
- Replaced `laptop_network_type` / `laptop_domain_name` with a single `is_domain_joined` flag throughout
- Removed `store_smc_config`, `trust_ope_certs`, and SMC-related registry operations
- Simplified interactive configuration by removing all SMC-related prompts
- Domain name is now read from the machine's computer system info instead of stored registry values

## 25.11.3
### credential script:
- New automated credentialing workflow (`credential.exe`) instead of (`credential.cmd`) with config file input instead of CLI prompting
- Enhanced error handling and initial checks (BIOS lock, admin privileges, config validation)
- Password storage in Windows Credential Manager (SMC admin passwords)
- Debug mode support (skips service installation, uses Python modules instead of exe)
- Added credential process logging in ope-credential.log
- Dynamic configuration summary with user confirmation
- Fixed LMS log file access denied
- LMS background sync disabled
### mgmt modules:
- Refactored credential process handling
- Minor updates to folder permissions, registry settings, and system time modules
### Lock Screen Widget
- Removed lock screen widget

## 25.8.25
### credential script:
- Removed change the time and license windows as it's handled by being on the domain.

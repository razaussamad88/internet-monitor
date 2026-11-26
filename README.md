# Internet Monitor

Real-time Windows desktop notifications when the internet goes down, repeated while it stays down, and again when it returns. Starts at boot, even when nobody is logged in. Standard library only, no third-party packages.

## How it works

Toasts can only be shown inside a logged-in user session, while a task that must run "even when not logged in" runs in the non-interactive session 0. So the work is split into two scheduled tasks that share an events file:

| Task | Trigger | Runs as | Job |
|---|---|---|---|
| `InternetMonitor-Service` | System startup | SYSTEM | Checks connectivity every 5 s (configurable). 3 consecutive failed checks = down. Appends down/up events to `%ProgramData%\InternetMonitor\events.jsonl`. Resumes an unfinished outage if restarted. |
| `InternetMonitor-Notifier` | User logon | the user | Reads new events (every 1 s) and shows toasts: **DOWN**, **STILL DOWN** (repeated every 5 s while down), **back**. Also summarises outages that happened while it wasn't running (e.g. before you logged in). |

Repeated toasts replace the previous one in Action Center instead of piling up. Both tasks restart automatically on failure and log errors instead of exiting.

### How "online" is decided

No public IPs or company servers are hardcoded. Each check asks the DNS servers configured in Windows (your ISP's / router's, IPv4 and IPv6, read instantly from the TCP/IP registry keys, with a PowerShell fallback) to resolve a random non-existent `.com` name. The name can't be answered from cache, so a valid reply (found or "doesn't exist") proves that server reached the internet. No reply, a timeout or a server error is a failed check. Servers are asked in parallel; any success means online. The DNS server list is re-read every 60 s (and after a failed check), so VPN / Wi-Fi changes are picked up.

## Requirements

- Windows 10/11 with Python 3.8+ installed **for all users** (python.org installer, "Install for all users"). The Microsoft Store Python and per-user installs can't be run by the SYSTEM account: the install script rejects the Store one and warns about per-user ones.
- Keep the project in a folder SYSTEM can read, e.g. `C:\InternetMonitor` (not inside a user profile).
- Nothing is machine-specific: paths come from the script's own folder, `%ProgramData%` and `%LOCALAPPDATA%`.

## Install (elevated PowerShell)

```powershell
cd <folder containing install.ps1>
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

This registers both tasks and starts them immediately; they also start automatically at boot/logon. Re-running the script replaces the tasks (old instances are stopped first).

| Option | Default | Meaning |
|---|---|---|
| `-IntervalSeconds` | 5 | How often connectivity is checked |
| `-Failures` | 3 | Consecutive failed checks before "down" is reported (`1` = fastest, more false alarms) |
| `-ReminderSeconds` | 5 | Repeat the notification this often while down (`0` = no repeats) |
| `-Python` | `pythonw.exe` on PATH | Interpreter to use; must be a system-wide install |

Example: `.\install.ps1 -IntervalSeconds 10 -ReminderSeconds 30`

`powershell -ExecutionPolicy Bypass -File .\install.ps1 -IntervalSeconds 10 -ReminderSeconds 30`

Uninstall: `.\uninstall.ps1` (removes both tasks; data in `%ProgramData%\InternetMonitor` is left behind and can be deleted manually).

## Commands

```
python internet_monitor.py test-toast                              # check notifications work
python internet_monitor.py status                                  # recent events
python internet_monitor.py monitor --interval 5 --failures 3 --remind 5
python internet_monitor.py notify --remind 5
```

Running `monitor` by hand in a console prints a line for every check and shows the toasts itself (no notifier needed). Don't run it together with the installed notifier or you'll get each toast twice, and don't run it while the installed service is running (it will refuse to start if it can't write to the shared data folder).

## Troubleshooting

- **No toasts after install:** toasts only appear in the Windows session the notifier runs in. The notifier task runs once per logged-in user (one instance per session), and `install.ps1` reports whether one is running in each active session. If you installed from a different (e.g. admin) account than the one you're using, log off and on once, or run `Start-ScheduledTask InternetMonitor-Notifier` from your own PowerShell. Check `%LOCALAPPDATA%\InternetMonitor\notifier.log` for `notifier started`.
- **`python` says "requires elevation":** `python.exe` has "Run this program as an administrator" set in its compatibility properties. Clear it (right-click `python.exe` → Properties → Compatibility). The scheduled tasks use `pythonw.exe` and are not affected.
- **Check the service:** `python internet_monitor.py status` shows recent events; `%ProgramData%\InternetMonitor\monitor.log` shows what the service is doing.

## Notes

- Toasts appear as "Internet Monitor": the notifier registers its own notification source (`InternetMonitor.Notifier`) under `HKCU\Software\Classes\AppUserModelId` on first use; no admin rights needed. You can mute it per app in Settings → System → Notifications.
- If no toast appears, check Windows Focus Assist / Do Not Disturb.
- The events file is trimmed automatically (newest 200 events kept once it passes 1000) and the notifier only reads newly appended data, so CPU and disk use stay negligible.
- Logs: `%ProgramData%\InternetMonitor\monitor.log` and `%LOCALAPPDATA%\InternetMonitor\notifier.log`.
- Limitation: if your router keeps answering the DNS lookup with a fake or cached reply while offline, outages would be missed. Test once by unplugging the router's internet cable.

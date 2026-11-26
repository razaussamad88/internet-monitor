"""Internet outage monitor with Windows desktop notifications.

Two cooperating parts (standard library only):

* ``monitor``  - headless checker. Runs at system start as SYSTEM (no login
  needed), probes connectivity and appends up/down events to a shared file.
* ``notify``   - runs in the user's session at logon, watches the shared
  events file and shows a Windows toast for each outage / recovery, including
  outages that happened while nobody was logged in.

Other commands: ``test-toast`` and ``status``.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_NAME = "InternetMonitor"
APP_ID = "InternetMonitor.Notifier"  # our own AppUserModelID for toasts
DATA_DIR = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / APP_NAME
EVENTS_FILE = DATA_DIR / "events.jsonl"
USER_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / APP_NAME
CURSOR_FILE = USER_DIR / "cursor.json"

MAX_EVENTS = 1000  # events file is trimmed to the newest KEEP_EVENTS when it exceeds this
KEEP_EVENTS = 200
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

log = logging.getLogger(APP_NAME)


def setup_logging(directory: Path, name: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(directory / name, maxBytes=512_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    if sys.stderr is not None:  # pythonw has no console
        log.addHandler(logging.StreamHandler())


def fmt_duration(seconds: float) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    return f"{m}m {s}s" if m else f"{s}s"


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


# --------------------------------------------------------------------------
# Connectivity check: ask the DNS servers configured in Windows (no hardcoded IPs)
# --------------------------------------------------------------------------
_dns_servers: list[str] = []
_dns_loaded_at = float("-inf")


def _registry_dns_servers() -> list[str]:
    """DNS servers from the TCP/IP interface registry keys (instant, works for SYSTEM at boot)."""
    import winreg
    found: list[str] = []
    for stack in ("Tcpip", "Tcpip6"):
        base = rf"SYSTEM\CurrentControlSet\Services\{stack}\Parameters\Interfaces"
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
        except OSError:
            continue
        with root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i)) as iface:
                        for value in ("NameServer", "DhcpNameServer"):
                            try:
                                found += str(winreg.QueryValueEx(iface, value)[0]).replace(",", " ").split()
                            except OSError:
                                pass
                except OSError:
                    continue
    return found


def _powershell_dns_servers() -> list[str]:
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "(Get-DnsClientServerAddress).ServerAddresses"],
        capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW,
    ).stdout
    return out.split()


def get_dns_servers(max_age: float) -> list[str]:
    """IPv4/IPv6 DNS servers configured in Windows (ISP / router), re-read when older than max_age."""
    global _dns_servers, _dns_loaded_at
    # An empty list (e.g. no network yet at boot) is re-checked quickly.
    if time.monotonic() - _dns_loaded_at < (max_age if _dns_servers else min(max_age, 5)):
        return _dns_servers
    try:
        found = _registry_dns_servers() or _powershell_dns_servers()
        # skip loopback, link-local and legacy site-local placeholders; keep order, drop duplicates
        _dns_servers = sorted(
            {s for s in found if not s.lower().startswith(("127.", "::1", "fe80", "fec0", "0.0.0.0"))}
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.error("could not read DNS servers: %s", exc)
    _dns_loaded_at = time.monotonic()
    return _dns_servers


def _dns_probe(server: str, timeout: float) -> bool:
    """Ask `server` for a random, non-existent name under .com.

    It can't answer that from cache, so a valid reply (NOERROR/NXDOMAIN) proves the
    server reached the internet. SERVFAIL, refusal or silence counts as failure.
    """
    txid = os.urandom(2)
    name = "im" + os.urandom(6).hex()
    question = b"".join(bytes([len(p)]) + p.encode() for p in (name, "com")) + b"\x00\x00\x01\x00\x01"
    query = txid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + question
    family = socket.AF_INET6 if ":" in server else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(query, (server, 53))
            data = s.recv(512)
    except OSError:
        return False
    return len(data) >= 12 and data[:2] == txid and bool(data[2] & 0x80) and (data[3] & 0x0F) in (0, 3)


def _any_dns_ok(servers: list[str], timeout: float) -> bool:
    pool = ThreadPoolExecutor(max_workers=len(servers))
    try:
        futures = [pool.submit(_dns_probe, s, timeout) for s in servers]
        return any(f.result() for f in as_completed(futures))
    finally:
        pool.shutdown(wait=False)


def is_online(timeout: float) -> bool:
    servers = get_dns_servers(max_age=60)
    if servers and _any_dns_ok(servers, timeout):
        return True
    # Network may have changed (VPN, Wi-Fi switch); re-read DNS servers at most every 15 s and retry.
    fresh = get_dns_servers(max_age=15)
    return bool(fresh) and fresh != servers and _any_dns_ok(fresh, timeout)


# --------------------------------------------------------------------------
# Events file (written by the monitor, read by the notifier)
# --------------------------------------------------------------------------
def read_new_events(offset: int) -> tuple[list[dict], int]:
    """Parse complete lines added after byte `offset`; returns (events, new_offset)."""
    try:
        size = EVENTS_FILE.stat().st_size
    except FileNotFoundError:
        return [], 0
    if size < offset:  # file was trimmed/replaced
        offset = 0
    if size == offset:
        return [], offset
    with EVENTS_FILE.open("rb") as f:
        f.seek(offset)
        data = f.read()
    complete = data[: data.rfind(b"\n") + 1]  # ignore a partially written last line
    events = []
    for line in complete.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events, offset + len(complete)


def read_events() -> list[dict]:
    return read_new_events(0)[0]


def append_event(event: dict) -> None:
    with EVENTS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")


def trim_events() -> None:
    events = read_events()
    if len(events) > MAX_EVENTS:
        tmp = EVENTS_FILE.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e) + "\n" for e in events[-KEEP_EVENTS:]), encoding="utf-8")
        tmp.replace(EVENTS_FILE)


# --------------------------------------------------------------------------
# Toast notifications
# --------------------------------------------------------------------------
TOAST_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$title = [Security.SecurityElement]::Escape($env:IM_TITLE)
$body = [Security.SecurityElement]::Escape($env:IM_BODY)
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$title</text><text>$body</text></binding></visual><audio src='ms-winsoundevent:Notification.Default'/></toast>")
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Tag = 'status'
$toast.Group = 'InternetMonitor'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:IM_APPID).Show($toast)
"""
_ENCODED_TOAST = base64.b64encode(TOAST_SCRIPT.encode("utf-16-le")).decode()


def register_app_id() -> None:
    """Register our own toast source (shown as "Internet Monitor") for the current user."""
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{APP_ID}") as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "Internet Monitor")


def show_toast(title: str, body: str) -> bool:
    try:
        register_app_id()
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", _ENCODED_TOAST],
            env={**os.environ, "IM_TITLE": title, "IM_BODY": body, "IM_APPID": APP_ID},
            capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.error("toast failed: %s", exc)
        return False
    if result.returncode != 0:
        log.error("toast failed: %s", (result.stderr or result.stdout).strip())
        return False
    return True


def remind_toast(down_since: float) -> None:
    show_toast(
        "Internet is STILL DOWN",
        f"Down for {fmt_duration(time.time() - down_since)} (since {fmt_time(down_since)}).",
    )


def notify_for(events: list[dict]) -> None:
    """Toast for one event, or a single summary when several were missed."""
    last = events[-1]
    down = last["status"] == "down"
    if len(events) == 1:
        if down:
            show_toast("Internet is DOWN", f"Connection lost at {fmt_time(last['down_since'])}.")
        else:
            show_toast(
                "Internet is back",
                f"Restored at {fmt_time(last['ts'])} after {fmt_duration(last['duration'])}.",
            )
        return
    outages = sum(1 for e in events if e["status"] == "down")
    if down:
        show_toast(
            "Internet is DOWN",
            f"Down since {fmt_time(last['down_since'])} ({outages} outages while you were away).",
        )
    else:
        show_toast(
            "Internet outages while you were away",
            f"{outages} outage(s); last one lasted {fmt_duration(last['duration'])}. Currently online.",
        )


# --------------------------------------------------------------------------
# Monitor (runs as SYSTEM at boot)
# --------------------------------------------------------------------------
def in_user_session() -> bool:
    """True when running in an interactive user session (not SYSTEM's session 0)."""
    try:
        session = ctypes.c_ulong()
        ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
        return session.value != 0
    except (AttributeError, OSError):
        return False


def run_monitor(interval: float, failures: int, timeout: float, remind: float) -> None:
    try:
        setup_logging(DATA_DIR, "monitor.log")
        trim_events()
    except PermissionError:
        sys.exit(f"No write access to {DATA_DIR}. Is the InternetMonitor-Service task running? "
                 "Stop it or run this from an elevated prompt.")
    # When started by hand in a desktop session there is no separate notifier, so toast directly.
    direct = in_user_session()
    log.info("monitor started (interval=%ss, failures=%s, direct toasts=%s)", interval, failures, direct)

    # Resume an outage recorded by a previous run so restarts don't duplicate "down" events.
    previous = read_events()
    down_since: float | None = previous[-1]["down_since"] if previous and previous[-1]["status"] == "down" else None
    fail_count = 0
    first_fail = 0.0
    last_remind = time.time()
    interactive = sys.stdout is not None and sys.stdout.isatty()

    def emit(event: dict) -> None:
        try:
            append_event(event)
        except OSError as exc:
            log.error("could not write event: %s", exc)
        if direct:
            threading.Thread(target=notify_for, args=([event],), daemon=True).start()

    while True:
        started = time.monotonic()
        try:
            online = is_online(timeout)
            if interactive:  # live heartbeat when run in a console
                state = "online" if online else f"OFFLINE (failed {fail_count + 1})"
                print(f"{datetime.now():%H:%M:%S} check: {state}", flush=True)
            now = time.time()
            if online:
                if down_since is not None:
                    emit({"ts": now, "status": "up", "down_since": down_since, "duration": now - down_since})
                    log.info("internet restored after %s", fmt_duration(now - down_since))
                    down_since = None
                fail_count = 0
            else:
                if fail_count == 0:
                    first_fail = now
                fail_count += 1
                if down_since is None and fail_count >= failures:
                    down_since = first_fail
                    emit({"ts": now, "status": "down", "down_since": down_since})
                    log.warning("internet DOWN since %s", fmt_time(down_since))
                    last_remind = now
                elif direct and down_since is not None and remind > 0 and now - last_remind >= remind:
                    threading.Thread(target=remind_toast, args=(down_since,), daemon=True).start()
                    last_remind = now
        except Exception:  # never let the service die
            log.exception("check failed")
        time.sleep(max(0.5, interval - (time.monotonic() - started)))


# --------------------------------------------------------------------------
# Notifier (runs in the logged-in user's session)
# --------------------------------------------------------------------------
def load_cursor() -> float | None:
    try:
        return float(json.loads(CURSOR_FILE.read_text())["ts"])
    except (OSError, ValueError, KeyError):
        return None


def save_cursor(ts: float) -> None:
    USER_DIR.mkdir(parents=True, exist_ok=True)
    CURSOR_FILE.write_text(json.dumps({"ts": ts}))


def run_notifier(poll: float, remind: float) -> None:
    setup_logging(USER_DIR, "notifier.log")
    # The task may start one notifier per logged-in session; allow only one per session.
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, rf"Local\{APP_ID}")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        log.info("notifier already running in this session; exiting")
        return
    log.info("notifier started (remind every %ss while down)", remind)
    history, offset = read_new_events(0)
    last_event = history[-1] if history else None
    cursor = load_cursor()
    if cursor is None:  # first run: only report a currently ongoing outage
        cursor = last_event["ts"] if last_event else 0.0
        if last_event and last_event["status"] == "down":
            notify_for([last_event])
        save_cursor(cursor)
    else:  # catch up on what happened while the notifier wasn't running
        missed = [e for e in history if e["ts"] > cursor]
        if missed:
            notify_for(missed)
            cursor = missed[-1]["ts"]
            save_cursor(cursor)
    last_remind = time.time()
    while True:
        try:
            added, offset = read_new_events(offset)
            if added:
                last_event = added[-1]
                notify_for(added)
                cursor = last_event["ts"]
                save_cursor(cursor)
                last_remind = time.time()
            elif remind > 0 and last_event and last_event["status"] == "down" and time.time() - last_remind >= remind:
                remind_toast(last_event["down_since"])
                last_remind = time.time()
        except Exception:  # never let the notifier die
            log.exception("notifier loop failed")
        time.sleep(poll)


# --------------------------------------------------------------------------
def print_status() -> None:
    events = read_events()
    if not events:
        print(f"No events yet ({EVENTS_FILE}). Online now: {is_online(3)}")
        return
    for e in events[-10:]:
        extra = f" (down {fmt_duration(e['duration'])})" if e["status"] == "up" else ""
        print(f"{datetime.fromtimestamp(e['ts']):%Y-%m-%d %H:%M:%S}  {e['status'].upper()}{extra}")
    print(f"Current: {'DOWN' if events[-1]['status'] == 'down' else 'UP'}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("monitor", help="run the connectivity checker")
    m.add_argument("--interval", type=float, default=5, help="seconds between checks")
    m.add_argument("--failures", type=int, default=3, help="consecutive failed checks before 'down'")
    m.add_argument("--timeout", type=float, default=3, help="per-check timeout in seconds")
    m.add_argument("--remind", type=float, default=5,
                   help="repeat the notification every N seconds while down (0 = off); only when run in a desktop session")
    n = sub.add_parser("notify", help="run the desktop notifier")
    n.add_argument("--poll", type=float, default=1, help="seconds between reads of the events file")
    n.add_argument("--remind", type=float, default=5, help="repeat the notification every N seconds while down (0 = off)")
    sub.add_parser("test-toast", help="show a test notification")
    sub.add_parser("status", help="print recent events")
    args = p.parse_args()

    if args.cmd == "monitor":
        run_monitor(args.interval, args.failures, args.timeout, args.remind)
    elif args.cmd == "notify":
        run_notifier(args.poll, args.remind)
    elif args.cmd == "test-toast":
        setup_logging(USER_DIR, "notifier.log")
        print("ok" if show_toast("Internet Monitor", "Test notification") else "failed (see notifier.log)")
    else:
        print_status()


if __name__ == "__main__":
    main()

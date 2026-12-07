"""Pi date/time: internet check, NTP sync and manual date/time (moved from the old script).

Clock changes use non-interactive `sudo -n` with timedatectl/systemctl; the
account running the dashboard needs passwordless sudo for those commands.
Keep Flask running as a normal user. Internet probes use plain HTTP so a wrong
Pi clock can't break a TLS check; they're never used as a time source.
"""

import logging
import os
import re
import subprocess
import threading
import time
import urllib.request
from datetime import datetime

from .logs import log_event

INTERNET_CHECK_INTERVAL = 60.0
INTERNET_PROBE_TIMEOUT = 4.0
INTERNET_PROBES = (
    ("http://connectivitycheck.gstatic.com/generate_204", 204, b""),
    ("http://www.msftconnecttest.com/connecttest.txt", 200, b"Microsoft Connect Test"),
)
TIME_SYNC_TIMEOUT = 45.0
TIME_SYNC_COOLDOWN = 30.0
CLOCK_CHANGE_COOLDOWN = 3.0
SYSTEMCTL = "/usr/bin/systemctl"
TIMEDATECTL = "/usr/bin/timedatectl"


# ==============================================================================
# system commands
# ==============================================================================

def check_internet_connection():
    """Known responses only, so redirects and captive portals count as offline."""
    for url, expected_status, expected_body in INTERNET_PROBES:
        try:
            probe = urllib.request.Request(url, headers={"User-Agent": "ADC-Dashboard/1.0"})
            with urllib.request.urlopen(probe, timeout=INTERNET_PROBE_TIMEOUT) as response:
                body = response.read(128)
                if response.geturl() == url and response.status == expected_status and body == expected_body:
                    return True, None
        except Exception:
            pass
    return False, ("Internet check failed: neither connection-check endpoint was reachable with "
                   "the expected response. Check Wi-Fi/Ethernet, DNS, firewall/proxy settings, "
                   "or a captive portal. Date/time was not synchronized.")


def run_clock_command(arguments):
    """Fixed OS commands, no shell, no password prompt, bounded wait."""
    try:
        result = subprocess.run(arguments, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=10, env={**os.environ, "LC_ALL": "C"})
    except FileNotFoundError as exc:
        raise RuntimeError("Required system clock command is not installed.") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("The system clock command timed out.") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[:350]
        raise RuntimeError(detail or "System clock command failed.")
    return result.stdout


def run_clock_admin_command(arguments, program=TIMEDATECTL):
    try:
        return run_clock_command(["sudo", "-n", program, *arguments])
    except RuntimeError as exc:
        raise RuntimeError(
            "Clock command failed. The dashboard account must have passwordless sudo "
            "permission for this command; removing its login password alone is not "
            "sufficient. Do not run Flask as root. " + str(exc)) from exc


def read_clock_status():
    output = run_clock_command([TIMEDATECTL, "show", "--property=NTP", "--property=NTPSynchronized"])
    properties = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if not {"NTP", "NTPSynchronized"}.issubset(properties):
        raise RuntimeError("Could not read the Pi's NTP synchronization status.")
    return properties


def check_clock_service_supported():
    """Don't touch a Pi that runs chrony/ntpd instead of systemd-timesyncd."""
    loaded = run_clock_command([SYSTEMCTL, "show", "systemd-timesyncd.service",
                                "--property=LoadState", "--value"]).strip()
    if loaded != "loaded":
        raise RuntimeError("This clock feature requires systemd-timesyncd; no clock setting was changed.")
    others = ("chrony.service", "chronyd.service", "ntp.service", "ntpd.service", "ntpsec.service")
    listing = run_clock_command([SYSTEMCTL, "list-unit-files", "--type=service", "--no-legend", "--no-pager"])
    installed = {line.split()[0] for line in listing.splitlines() if line.split()}
    if installed.intersection(others):
        raise RuntimeError("Another NTP service is installed. This feature supports timesyncd-only "
                           "systems; no clock setting was changed.")


def force_system_time_sync(stop_event):
    """Restart timesyncd and wait for a NEW NTP reply, not just an enabled service."""
    service = run_clock_command([SYSTEMCTL, "show", "systemd-timesyncd.service",
                                 "--property=LoadState", "--property=ActiveState"])
    properties = dict(line.split("=", 1) for line in service.splitlines() if "=" in line)
    if properties.get("LoadState") != "loaded":
        raise RuntimeError("systemd-timesyncd is unavailable. This feature requires Raspberry Pi OS "
                           "with systemd-timesyncd; no other clock service was changed.")
    if properties.get("ActiveState") != "active":
        raise RuntimeError("systemd-timesyncd is not running. Have an administrator enable it with "
                           "'sudo timedatectl set-ntp true'.")
    if stop_event.is_set():
        raise RuntimeError("Time synchronization cancelled during shutdown.")
    run_clock_admin_command(["restart", "systemd-timesyncd.service"], program=SYSTEMCTL)
    deadline = time.monotonic() + TIME_SYNC_TIMEOUT
    last_error = None
    while not stop_event.is_set() and time.monotonic() < deadline:
        try:
            clock = read_clock_status()
            report = run_clock_command([TIMEDATECTL, "timesync-status", "--no-pager"])
            packets = re.search(r"^\s*Packet count:\s*(\d+)\s*$", report, re.MULTILINE)
            # restart resets the packet counter; NTP=yes alone proves nothing
            if clock["NTP"] == "yes" and clock["NTPSynchronized"] == "yes" and packets and int(packets[1]) > 0:
                return
            last_error = None
        except RuntimeError as exc:
            last_error = str(exc)
        stop_event.wait(1.0)
    if stop_event.is_set():
        raise RuntimeError("Time synchronization cancelled during shutdown.")
    raise RuntimeError(f"Internet check passed, but a fresh NTP synchronization could not be verified "
                       f"within {TIME_SYNC_TIMEOUT:g} seconds. Check the configured NTP server and UDP port "
                       "123; web access does not guarantee NTP access." + (" " + last_error if last_error else ""))


def validate_manual_datetime(value):
    """Real calendar date with whole seconds, Pi local time -> 'YYYY-MM-DD HH:MM:SS'."""
    if not isinstance(value, str) or not re.fullmatch(r"20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", value):
        raise ValueError("Use a date/time from 2000 through 2099, including seconds.")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")


def apply_manual_time(canonical):
    wanted = datetime.strptime(canonical, "%Y-%m-%d %H:%M:%S")
    if datetime.fromtimestamp(time.mktime(wanted.timetuple())) != wanted:
        raise ValueError("That local time does not exist in the Pi timezone (daylight-saving transition).")
    check_clock_service_supported()
    run_clock_admin_command(["set-ntp", "false"])
    if read_clock_status()["NTP"] != "no":
        raise RuntimeError("NTP is still enabled; the requested clock change was not applied.")
    try:
        run_clock_admin_command(["set-time", canonical])
        if abs((datetime.now() - wanted).total_seconds()) > 5:
            raise RuntimeError("The resulting Pi clock did not match the requested local time.")
    except Exception as exc:
        raise RuntimeError("NTP was disabled, but setting/verifying the clock failed. NTP stays disabled "
                           "until Sync time is clicked. " + str(exc)) from exc


def resume_ntp():
    check_clock_service_supported()
    run_clock_admin_command(["set-ntp", "true"])
    if read_clock_status()["NTP"] != "yes":
        raise RuntimeError("Could not verify that NTP was enabled.")


# ==============================================================================
# background worker
# ==============================================================================

class ClockManager:
    """Checks internet/NTP every minute; runs sync and manual-time requests."""

    def __init__(self, stop_event):
        self._stop = stop_event
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._request = None
        self._last_sync_request = None
        self._last_clock_request = None
        self.status = {
            "busy": False, "phase": "waiting", "manual_time_mode": None, "internet_connected": None,
            "ntp_synchronized": None, "last_checked": None, "last_sync": None,
            "message": "Waiting for internet/time check...", "error": None,
        }

    def snapshot(self):
        with self._lock:
            return dict(self.status)

    def _update(self, **changes):
        with self._lock:
            self.status.update(changes)

    def request(self, action, local_datetime=None):
        """Queue 'sync' or 'set_manual'. Returns an error string or None."""
        now = time.monotonic()
        with self._lock:
            if self.status["busy"] or self._request or self._wake.is_set():
                return "A clock or connection operation is already running. Please wait."
            if self._last_clock_request is not None and now - self._last_clock_request < CLOCK_CHANGE_COOLDOWN:
                return f"Please wait {CLOCK_CHANGE_COOLDOWN:g} seconds between clock requests."
            if action == "sync":
                if self._last_sync_request is not None and now - self._last_sync_request < TIME_SYNC_COOLDOWN:
                    return f"Please wait {TIME_SYNC_COOLDOWN:g} seconds between manual time-sync requests."
                self._last_sync_request = now
            self._last_clock_request = now
            self._request = {"action": action, "datetime": local_datetime}
            self.status.update(busy=True, phase="queued", error=None,
                               message="Clock request queued. Waiting for confirmation from the Pi...")
            self._wake.set()
        return None

    def start(self):
        threading.Thread(target=self._run, name="clock", daemon=True).start()

    def stop(self):
        self._wake.set()

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                self._wake.clear()
                command, self._request = self._request, None
                previous_error = self.status["error"]
            self._update(busy=True, phase="checking", error=None,
                         message="Checking the Pi's clock and internet connection...")
            try:
                self._check(command)
            except Exception as exc:
                message = str(exc)
                try:
                    clock = read_clock_status()
                    self._update(manual_time_mode=clock["NTP"] != "yes",
                                 ntp_synchronized=clock["NTP"] == "yes" and clock["NTPSynchronized"] == "yes")
                except Exception:
                    self._update(manual_time_mode=None, ntp_synchronized=None)
                self._update(phase="error", error=message, message=message)
                if message != previous_error:
                    logging.error("Internet/time check: %s", message)
            finally:
                self._update(busy=False)
            deadline = time.monotonic() + INTERNET_CHECK_INTERVAL
            while not self._stop.is_set() and time.monotonic() < deadline:
                if self._wake.wait(0.25):
                    break

    def _check(self, command):
        now_iso = lambda: datetime.now().astimezone().isoformat(timespec="seconds")
        clock = read_clock_status()
        manual = clock["NTP"] != "yes"
        self._update(manual_time_mode=manual, ntp_synchronized=not manual and clock["NTPSynchronized"] == "yes")
        if command and command["action"] == "set_manual":
            old_time = now_iso()
            self._update(phase="setting-time", message="Disabling NTP and applying the requested date/time...")
            apply_manual_time(command["datetime"])
            self._update(manual_time_mode=True, ntp_synchronized=False, phase="manual", error=None,
                         message="Manual date/time applied. Automatic NTP is disabled until you click Sync time.")
            log_event({"event": "SYSTEM_TIME_CHANGED", "previous_time": old_time,
                       "requested_pi_local_time": command["datetime"], "mode": "manual"})
            return
        if command and command["action"] == "sync":
            self._update(phase="enabling-ntp", message="Re-enabling automatic NTP synchronization...")
            resume_ntp()
            manual = False
            self._update(manual_time_mode=False)
        online, error = check_internet_connection()
        self._update(internet_connected=online, last_checked=now_iso())
        if not online:
            raise RuntimeError(error)
        if manual:
            self._update(phase="manual", error=None, message="Internet reachable. Manual time mode: NTP is "
                         "disabled. Click Sync time to resume automatic time.")
            return
        synchronized = read_clock_status()["NTPSynchronized"] == "yes"
        if command and command["action"] == "sync":
            self._update(phase="syncing", message="Internet reachable. Requesting a fresh NTP sync...")
            force_system_time_sync(self._stop)
            self._update(last_sync=now_iso())
            synchronized = True
        self._update(phase="complete" if synchronized else "waiting-ntp", error=None, ntp_synchronized=synchronized,
                     message=("Internet reachable. Pi date/time is synchronized by NTP." if synchronized else
                              "Automatic NTP is enabled; waiting for the system service. Click Sync time "
                              "for an immediate sync."))

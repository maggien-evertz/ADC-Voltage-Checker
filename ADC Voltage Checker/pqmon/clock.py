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

INTERNET_CHECK_INTERVAL = 60.0          # seconds between background checks
INTERNET_PROBE_TIMEOUT = 4.0            # per probe URL
# (url, expected HTTP status, expected body): the public "am I online?" pages Android
# and Windows use. Either one answering exactly like this counts as online.
INTERNET_PROBES = (
    ("http://connectivitycheck.gstatic.com/generate_204", 204, b""),
    ("http://www.msftconnecttest.com/connecttest.txt", 200, b"Microsoft Connect Test"),
)
TIME_SYNC_TIMEOUT = 45.0                # how long to wait for a fresh NTP reply after "Sync time"
TIME_SYNC_COOLDOWN = 30.0               # minimum gap between "Sync time" requests
CLOCK_CHANGE_COOLDOWN = 3.0             # minimum gap between any two clock requests
# Full paths, so sudo rules can name the exact program and PATH can't substitute another.
SYSTEMCTL = "/usr/bin/systemctl"
TIMEDATECTL = "/usr/bin/timedatectl"


# ==============================================================================
# system commands
# The OS commands run on the clock thread (ClockManager below), never in a web request.
# timedatectl reads/sets the system clock and the NTP on/off switch; systemctl
# checks and restarts systemd-timesyncd, the Pi's built-in NTP client.
# Any failure is raised as RuntimeError/ValueError with a message the Settings page shows.
# ==============================================================================

def check_internet_connection():
    """Known responses only, so redirects and captive portals count as offline.
    Returns (True, None) or (False, message for the Settings page)."""
    for url, expected_status, expected_body in INTERNET_PROBES:
        try:
            probe = urllib.request.Request(url, headers={"User-Agent": "ADC-Dashboard/1.0"})
            with urllib.request.urlopen(probe, timeout=INTERNET_PROBE_TIMEOUT) as response:
                body = response.read(128)
                # urlopen follows redirects silently; geturl() != url means we were redirected
                if response.geturl() == url and response.status == expected_status and body == expected_body:
                    return True, None
        except Exception:
            pass                                # unreachable/timeout/HTTP error: try the next probe
    return False, ("Internet check failed: neither connection-check endpoint was reachable with "
                   "the expected response. Check Wi-Fi/Ethernet, DNS, firewall/proxy settings, "
                   "or a captive portal. Date/time was not synchronized.")


def run_clock_command(arguments):
    """Fixed OS commands, no shell, no password prompt, bounded wait.

    arguments is a list, so nothing is interpreted by a shell. stdin is empty so a
    command can never sit waiting for input; LC_ALL=C keeps the output in English so
    the parsing below works whatever the Pi's language. Returns stdout; a non-zero exit
    becomes RuntimeError with the command's own message (shortened)."""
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
    """Run a command that changes the system (needs root) through sudo.
    -n = non-interactive: fail at once instead of asking for a password, so the
    dashboard account needs a passwordless sudo rule for these exact commands."""
    try:
        return run_clock_command(["sudo", "-n", program, *arguments])
    except RuntimeError as exc:
        raise RuntimeError(
            "Clock command failed. The dashboard account must have passwordless sudo "
            "permission for this command; removing its login password alone is not "
            "sufficient. Do not run Flask as root. " + str(exc)) from exc


def read_clock_status():
    """{"NTP": "yes"/"no", "NTPSynchronized": "yes"/"no"} from timedatectl (no sudo needed).
    NTP = automatic time is switched on; NTPSynchronized = the clock is currently in sync."""
    output = run_clock_command([TIMEDATECTL, "show", "--property=NTP", "--property=NTPSynchronized"])
    properties = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if not {"NTP", "NTPSynchronized"}.issubset(properties):
        raise RuntimeError("Could not read the Pi's NTP synchronization status.")
    return properties


def check_clock_service_supported():
    """Don't touch a Pi that runs chrony/ntpd instead of systemd-timesyncd.
    The sync/manual code is written for timesyncd only (it restarts that service and
    reads its packet count), so with another NTP service it changes nothing rather
    than guess. Raises RuntimeError."""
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
    """Restart timesyncd and wait for a NEW NTP reply, not just an enabled service.
    Polls once a second for up to TIME_SYNC_TIMEOUT; stop_event cuts the wait short
    at shutdown. Returns when synced, otherwise raises RuntimeError."""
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
            last_error = str(exc)               # keep trying; reported only if we time out
        stop_event.wait(1.0)
    if stop_event.is_set():
        raise RuntimeError("Time synchronization cancelled during shutdown.")
    raise RuntimeError(f"Internet check passed, but a fresh NTP synchronization could not be verified "
                       f"within {TIME_SYNC_TIMEOUT:g} seconds. Check the configured NTP server and UDP port "
                       "123; web access does not guarantee NTP access." + (" " + last_error if last_error else ""))


def validate_manual_datetime(value):
    """Real calendar date with whole seconds, Pi local time -> 'YYYY-MM-DD HH:MM:SS'.
    Input is the Settings page's datetime-local value ('YYYY-MM-DDTHH:MM:SS'). Called by the
    web route before queueing, so bad input is rejected at once; strptime rejects
    impossible dates such as Feb 30 (ValueError -> HTTP 400)."""
    if not isinstance(value, str) or not re.fullmatch(r"20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", value):
        raise ValueError("Use a date/time from 2000 through 2099, including seconds.")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")


def apply_manual_time(canonical):
    """Switch NTP off and set the clock to canonical (output of validate_manual_datetime).
    NTP must be off first, otherwise timedatectl refuses set-time (and timesyncd would
    put the time back). The result is checked to within 5 s."""
    wanted = datetime.strptime(canonical, "%Y-%m-%d %H:%M:%S")
    # local -> epoch -> local: a time skipped by a daylight-saving jump doesn't come back the same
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
    """Switch automatic NTP time back on (after a manual time). Raises RuntimeError."""
    check_clock_service_supported()
    run_clock_admin_command(["set-ntp", "true"])
    if read_clock_status()["NTP"] != "yes":
        raise RuntimeError("Could not verify that NTP was enabled.")


# ==============================================================================
# background worker
# ==============================================================================

class ClockManager:
    """Checks internet/NTP every minute; runs sync and manual-time requests.

    A sync can take most of a minute, so the clock commands run on this background thread.
    The web route only queues a request (request()) and returns at once; the Settings
    page then follows progress through status, which /api/live includes as "network".
    _lock guards status and the pending request, which both threads touch.
    """

    def __init__(self, stop_event):
        self._stop = stop_event
        self._lock = threading.Lock()
        self._wake = threading.Event()             # set to end the 60 s wait early (new request/stop)
        self._request = None                       # the one pending request, or None
        self._last_sync_request = None             # monotonic times, for the cooldowns
        self._last_clock_request = None
        # phase: waiting/queued/checking/setting-time/enabling-ntp/syncing/manual/
        # complete/waiting-ntp/error. manual_time_mode/ntp_synchronized/internet_connected
        # are None while unknown.
        self.status = {
            "busy": False, "phase": "waiting", "manual_time_mode": None, "internet_connected": None,
            "ntp_synchronized": None, "last_checked": None, "last_sync": None,
            "message": "Waiting for internet/time check...", "error": None,
        }

    def snapshot(self):
        """Copy of status for the web thread (a copy, so it can't change while being sent)."""
        with self._lock:
            return dict(self.status)

    def _update(self, **changes):
        """Change status fields under the lock."""
        with self._lock:
            self.status.update(changes)

    def request(self, action, local_datetime=None):
        """Queue 'sync' or 'set_manual'. Returns an error string or None.
        Called from the web thread. Only one request at a time, with cooldowns, so
        repeated clicks can't stack up sudo/clock changes."""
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
            self._wake.set()                        # run it now instead of at the next minute
        return None

    def start(self):
        """Start the clock thread; it does a first check straight away."""
        threading.Thread(target=self._run, name="clock", daemon=True).start()

    def stop(self):
        """Wake the thread so it notices the shared stop_event (already set by the caller)."""
        self._wake.set()

    def _run(self):
        """Clock thread loop: take any pending request, run a check (plus the request),
        publish the result in status, then wait up to a minute or until woken."""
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
                # show the error, but still report the clock mode as well as we can
                message = str(exc)
                try:
                    clock = read_clock_status()
                    self._update(manual_time_mode=clock["NTP"] != "yes",
                                 ntp_synchronized=clock["NTP"] == "yes" and clock["NTPSynchronized"] == "yes")
                except Exception:
                    self._update(manual_time_mode=None, ntp_synchronized=None)
                self._update(phase="error", error=message, message=message)
                # log only when the error changes, not every minute while e.g. offline
                if message != previous_error:
                    logging.error("Internet/time check: %s", message)
            finally:
                self._update(busy=False)
            # sleep up to a minute in short steps, so a request or stop is picked up quickly
            deadline = time.monotonic() + INTERNET_CHECK_INTERVAL
            while not self._stop.is_set() and time.monotonic() < deadline:
                if self._wake.wait(0.25):
                    break

    def _check(self, command):
        """One pass: read the NTP mode, apply the request if any, check the internet and
        report the result in status. Raises on failure (_run turns that into phase "error").
        set_manual: NTP off + set the time, then stop (no internet check needed).
        sync:       NTP back on, internet check, then wait for a fresh NTP reply.
        None:       just the routine check; no clock change."""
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
            # recorded in the log, because timestamps around this point jump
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
            # the user chose manual time: don't switch NTP back on by ourselves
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

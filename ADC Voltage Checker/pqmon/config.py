"""Constants, file locations and the user settings stored in data/settings.json.

Fixed values (pins, SPI speeds, timing) are plain module constants: change them
here and restart. Values the user can change at run time live in Settings,
which the Settings page edits and every thread reads through snapshot().
"""

import json
import math
import os
import threading
from pathlib import Path

# ==============================================================================
# file locations (PQMON_DATA_DIR overrides where data is kept, e.g. for testing)
# ==============================================================================

# BASE_DIR is the folder holding pq_monitor.py (this file is in BASE_DIR/pqmon/).
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("PQMON_DATA_DIR") or BASE_DIR / "data")
DB_PATH = DATA_DIR / "pqmon.db"
SETTINGS_PATH = DATA_DIR / "settings.json"
LOG_DIR = DATA_DIR / "logs"
STATIC_DIR = BASE_DIR / "static"
NATIVE_DIR = BASE_DIR / "native"

# ==============================================================================
# hardware: ISO ADC 7 click (AMC131M03) on the Pi's SPI0
# ==============================================================================

SPI_BUS = 0
SPI_DEVICE = 0                      # chip select CE0
SPI_PATH = f"/dev/spidev{SPI_BUS}.{SPI_DEVICE}"   # Linux device the C reader opens
RST_BCM = 24                        # GPIO24 (BCM numbering) -> ADC reset line, active low
XEN_BCM = 25                        # GPIO25 (BCM numbering) -> board's XEN control line
SPI_MODE = 0b01                     # SPI mode 1 (clock idles low, data sampled on falling edge), as the AMC131M03 needs
SPI_HZ_SETUP = 500_000              # register writes and the rate probe
SPI_HZ_FAST = 4_000_000             # sample reading (15-byte frame takes ~30 us)

# The AMC131M03 input range is +/-1.2 V and each sample is a signed 24-bit
# number, so full scale (2^23 codes) = 1.2 V. Multiply by the divider ratio
# (ratio_l / ratio_n below) to get the real mains voltage.
VOLTS_PER_CODE = 1.2 / (1 << 23)    # signed 24-bit code -> volts at the ADC pin (gain 1)
TARGET_RATE_HZ = 8000               # fast C reader
FALLBACK_RATE_HZ = 1000             # Python reader, used when the C reader can't be built
CONTINUOUS_TARGET_HZ = 600          # rate of the 30-day continuous recording
                                    # (dsp keeps every Nth sample, N = rate / 600 rounded, to save disk)

# ==============================================================================
# processing and recording
# ==============================================================================

PRE_EVENT_SECONDS = 2.0             # clip keeps this much before an event...
POST_EVENT_SECONDS = 2.0            # ...and this much after it ends
MAX_CLIP_SECONDS = 60.0             # longest full-rate clip for one capture
SUMMARY_SECONDS = 0.05              # RMS/frequency summary interval
TREND_SECONDS = 600                 # live trend charts show the last 10 minutes
SPIKE_HOLD_SECONDS = 0.1            # spikes closer than this are one event
DISTORTION_HOLD_SECONDS = 1.0       # misshapen cycles closer than this are one DISTORTION event
THD_CYCLES = 10                     # THD is measured over this many cycles (like IEC 61000-4-7)
THD_MAX_HARMONIC = 40               # highest harmonic counted in THD (fewer if the sample rate is too low)
WARMUP_SECONDS = 1.0                # no event detection right after start
STORE_LSB_V = 0.02                  # recordings stored as int16 steps of 20 mV
                                    # (int16 = +/-32767 steps -> about +/-655 V before clipping)
FREQ_MIN_HZ, FREQ_MAX_HZ = 40.0, 75.0   # frequency readings outside this band are treated as noise and dropped

SQRT2 = math.sqrt(2.0)              # RMS -> peak for a sine wave (120 V RMS = 169.7 V peak)

# ==============================================================================
# user settings (editable on the Settings page)
# ==============================================================================

# name: (default, minimum, maximum) - numbers are range-checked on save.
# To add a numeric setting, add a line here; Settings picks up the default and
# the limits automatically.
SETTING_LIMITS = {
    "ratio_l": (500.0, 10.0, 100000.0),        # CH0 divider: real volts per ADC volt (Line-ground)
    "ratio_n": (500.0, 10.0, 100000.0),        # CH1 divider (Neutral-ground)
    "nominal_v": (120.0, 1.0, 1000.0),         # declared Line-Neutral RMS voltage
    "nominal_hz": (60.0, 40.0, 75.0),
    "sag_pct": (90.0, 11.0, 99.0),             # sag starts below this % of nominal
    "swell_pct": (110.0, 101.0, 200.0),        # swell starts above this %
    "interruption_pct": (10.0, 1.0, 50.0),     # interruption below this %
    "brownout_pct": (95.0, 50.0, 99.5),        # brownout: RMS below this %...
    "brownout_s": (60.0, 1.0, 3600.0),         # ...for longer than this (a sag lasting this long becomes one too)
    "hysteresis_pct": (2.0, 0.0, 10.0),        # event ends this far back inside the limits
    "spike_pct": (120.0, 101.0, 400.0),        # instantaneous |V| above this % of nominal peak
    "shape_pct": (8.0, 0.5, 100.0),            # distortion: a cycle's harmonics differ from the cycle before by this % (real ADC noise ~1.5-3 %)
    "thd_pct": (8.0, 1.0, 100.0),              # distortion: total harmonic distortion above this %
    "ng_warn_v": (5.0, 0.5, 100.0),            # neutral-ground RMS warning level
    "retention_days": (30.0, 1.0, 3650.0),
    "min_free_gb": (2.0, 0.1, 1000.0),         # oldest recording is deleted below this free space
    "asterion_range_v": (200.0, 10.0, 1000.0), # Asterion export: 1.0 in .abw = this range's peak (V x sqrt 2)
}
# Free-text settings: name -> default. Trimmed to 80 characters on save.
TEXT_SETTINGS = {"site_name": "AC Power Quality Monitor"}


class Settings:
    """Thread-safe settings, saved to data/settings.json on every change.

    Several threads use this object at once (web requests change it, the
    processor reads it), so every access to the values goes through a lock.
    `version` goes up by one on every saved change; readers such as the
    processor compare it to the last version they saw and only take a new
    snapshot when it has changed.
    """

    def __init__(self, path=SETTINGS_PATH):
        """Start from the defaults, then overlay whatever valid values the file holds.

        A missing file is normal on first run. An unreadable or invalid file is
        reported and the defaults are used, so a bad settings file never stops
        the monitor from starting. Note an out-of-range value in the file makes
        _validate raise ValueError, which also falls back to all defaults.
        """
        self._path = Path(path)
        self._lock = threading.Lock()
        self._values = {name: limits[0] for name, limits in SETTING_LIMITS.items()}
        self._values.update(TEXT_SETTINGS)
        self.version = 0
        try:
            stored = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                self._values.update(self._validate(stored))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            print(f"Settings file unreadable, using defaults: {exc}")

    def snapshot(self):
        """Return a copy of all current values (name -> value).

        A copy, so the caller can use it without holding the lock and without
        seeing a half-applied update from another thread.
        """
        with self._lock:
            return dict(self._values)

    def update(self, changes):
        """Validate, apply and save. Raises ValueError with a readable message.

        `changes` may hold just some settings. Unknown names are ignored. If
        anything is invalid nothing is changed. Returns the new full set of values.
        """
        clean = self._validate(changes)
        with self._lock:
            # Check the ordering on the merged result, because a change to one
            # limit can conflict with a limit that wasn't part of this update.
            merged = {**self._values, **clean}
            if not (merged["interruption_pct"] < merged["sag_pct"] < merged["brownout_pct"]
                    < 100 < merged["swell_pct"]):
                raise ValueError("Limits must be ordered: interruption < sag < brownout < 100 < swell.")
            self._values = merged
            self.version += 1
            # Write to a .tmp file and then rename it over the real file. The
            # rename replaces the file in one step, so a crash mid-write leaves the
            # old settings.json intact instead of a half-written one.
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._values, indent=2), encoding="utf-8")
            tmp.replace(self._path)
            return dict(self._values)

    @staticmethod
    def _validate(changes):
        """Check and convert raw values (e.g. strings from the web form).

        Returns a dict of the recognised settings with numbers as floats and
        text trimmed. Raises ValueError on the first bad value. Unknown names
        are skipped (e.g. settings from an older version in settings.json).
        """
        clean = {}
        for name, value in changes.items():
            if name in SETTING_LIMITS:
                _, low, high = SETTING_LIMITS[name]
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    raise ValueError(f"{name} must be a number.") from None
                if not (math.isfinite(number) and low <= number <= high):
                    raise ValueError(f"{name} must be between {low:g} and {high:g}.")
                clean[name] = number
            elif name in TEXT_SETTINGS:
                text = str(value).strip()[:80]
                clean[name] = text or TEXT_SETTINGS[name]
        return clean

"""Constants, file locations and the user settings stored in data/settings.json."""

import json
import math
import os
import threading
from pathlib import Path

# ==============================================================================
# file locations (PQMON_DATA_DIR overrides where data is kept, e.g. for testing)
# ==============================================================================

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
SPI_DEVICE = 0
SPI_PATH = f"/dev/spidev{SPI_BUS}.{SPI_DEVICE}"
RST_BCM = 24
XEN_BCM = 25
SPI_MODE = 0b01
SPI_HZ_SETUP = 500_000              # register writes and the rate probe
SPI_HZ_FAST = 4_000_000             # sample reading (15-byte frame takes ~30 us)

VOLTS_PER_CODE = 1.2 / (1 << 23)    # signed 24-bit code -> volts at the ADC pin (gain 1)
TARGET_RATE_HZ = 8000               # fast C reader
FALLBACK_RATE_HZ = 1000             # Python reader, used when the C reader can't be built
CONTINUOUS_TARGET_HZ = 600          # rate of the 30-day continuous recording

# ==============================================================================
# processing and recording
# ==============================================================================

PRE_EVENT_SECONDS = 2.0             # clip keeps this much before an event...
POST_EVENT_SECONDS = 2.0            # ...and this much after it ends
MAX_CLIP_SECONDS = 60.0             # longest full-rate clip for one capture
SUMMARY_SECONDS = 0.05              # RMS/frequency summary interval
TREND_SECONDS = 600                 # live trend charts show the last 10 minutes
SPIKE_HOLD_SECONDS = 0.1            # spikes closer than this are one event
WARMUP_SECONDS = 1.0                # no event detection right after start
STORE_LSB_V = 0.02                  # recordings stored as int16 steps of 20 mV
FREQ_MIN_HZ, FREQ_MAX_HZ = 40.0, 75.0

SQRT2 = math.sqrt(2.0)

# ==============================================================================
# user settings (editable on the Settings page)
# ==============================================================================

# name: (default, minimum, maximum) - numbers are range-checked on save
SETTING_LIMITS = {
    "ratio_l": (500.0, 10.0, 100000.0),        # CH0 divider: real volts per ADC volt (Line-ground)
    "ratio_n": (500.0, 10.0, 100000.0),        # CH1 divider (Neutral-ground)
    "nominal_v": (120.0, 1.0, 1000.0),         # declared Line-Neutral RMS voltage
    "nominal_hz": (60.0, 40.0, 75.0),
    "sag_pct": (90.0, 11.0, 99.0),             # sag starts below this % of nominal
    "swell_pct": (110.0, 101.0, 200.0),        # swell starts above this %
    "interruption_pct": (10.0, 1.0, 50.0),     # interruption below this %
    "hysteresis_pct": (2.0, 0.0, 10.0),        # event ends this far back inside the limits
    "spike_pct": (120.0, 101.0, 400.0),        # instantaneous |V| above this % of nominal peak
    "ng_warn_v": (5.0, 0.5, 100.0),            # neutral-ground RMS warning level
    "retention_days": (30.0, 1.0, 3650.0),
    "min_free_gb": (2.0, 0.1, 1000.0),         # oldest recording is deleted below this free space
    "asterion_range_v": (200.0, 10.0, 1000.0), # Asterion export: 1.0 in .abw = this range's peak (V x sqrt 2)
}
TEXT_SETTINGS = {"site_name": "AC Power Quality Monitor"}


class Settings:
    """Thread-safe settings, saved to data/settings.json on every change."""

    def __init__(self, path=SETTINGS_PATH):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._values = {name: limits[0] for name, limits in SETTING_LIMITS.items()}
        self._values.update(TEXT_SETTINGS)
        self.version = 0
        try:
            stored = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                self._values.update(self._validate(stored, partial=True))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            print(f"Settings file unreadable, using defaults: {exc}")

    def snapshot(self):
        with self._lock:
            return dict(self._values)

    def update(self, changes):
        """Validate, apply and save. Raises ValueError with a readable message."""
        clean = self._validate(changes, partial=True)
        with self._lock:
            merged = {**self._values, **clean}
            if not merged["interruption_pct"] < merged["sag_pct"] < 100 < merged["swell_pct"]:
                raise ValueError("Limits must be ordered: interruption < sag < 100 < swell.")
            self._values = merged
            self.version += 1
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._values, indent=2), encoding="utf-8")
            tmp.replace(self._path)
            return dict(self._values)

    @staticmethod
    def _validate(changes, partial):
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
            elif not partial:
                raise ValueError(f"Unknown setting {name}.")
        return clean

"""Export a recorded event as one waveform file the AMETEK Asterion can replay.

The Asterion's arbitrary waveforms are single cycles of 1024 points. Virtual
Panels (Arbitrary Waveform Generation) loads them as .abw or .csv text, both
with the same layout (see test.abw / test2.csv):

    <file name>,  \r\n             first line
    0,0\r\n                        then 1024 lines "phase degrees,value"
    0,0.00613507779349364\r\n      degrees = round(i * 360 / 1024) (0..360)
    ...                            value normalized: 1.0 = full-scale peak of the
                                   voltage range (200 V range -> 282.8 V),
                                   up to 15 significant digits

The export is the event's worst Line-Neutral cycle (deepest for a sag or
interruption, highest for a swell, largest peak for a spike, highest N-G for
Neutral-Ground High), cut at rising zero crossings and resampled to 1024 points.
The player can instead export the cycle under its playhead.
"""

import time

import numpy as np

from .config import SQRT2
from .dsp import rising_crossings

POINTS_PER_CYCLE = 1024
DEGREES = [round(i * 360 / POINTS_PER_CYCLE) for i in range(POINTS_PER_CYCLE)]   # same rounding as Virtual Panels
KIND_NAMES = {"SAG": "Sag", "SWELL": "Swell", "INTERRUPTION": "Interruption",
              "SPIKE": "Spike", "NG_HIGH": "Neutral-Ground-High"}


def waveform_text(filename, volts, full_scale_peak):
    """One waveform in Virtual Panels' .abw/.csv layout (values clipped to +/-1)."""
    values = np.clip(np.asarray(volts, dtype=np.float64) / full_scale_peak, -1.0, 1.0)
    lines = [f"{filename},  "] + [f"{d},{_number(v)}" for d, v in zip(DEGREES, values)]
    return "\r\n".join(lines) + "\r\n"


def _number(value):
    """15 significant digits written as a plain decimal, like Virtual Panels (no 1e-05, no -0)."""
    text = f"{value:.15g}"
    if "e" in text:
        text = np.format_float_positional(float(text), trim="-")
    return "0" if float(text) == 0 else text


def split_cycles(ln, rate, nominal_v, nominal_hz):
    """Cycle boundaries (fractional sample positions); nominal-length pieces where
    there are no zero crossings (e.g. during an interruption)."""
    period = rate / nominal_hz
    crossings = rising_crossings(ln, 0.05 * nominal_v * SQRT2)
    pos = float(crossings[0]) if len(crossings) else 0.0
    bounds = [pos]
    last = len(ln) - 1
    while True:
        near = crossings[(crossings > pos + 0.7 * period) & (crossings < pos + 1.4 * period)]
        nxt = float(near[0]) if len(near) else pos + period
        if nxt > last:
            return bounds
        bounds.append(nxt)
        pos = nxt


def worst_cycle(event, clip, cfg, at=None):
    """(L-N samples, (start, end) sample positions) of the cycle that best shows the
    event, or, when `at` (epoch seconds) is given, of the cycle containing that moment."""
    rate = clip["rate"]
    lg = clip["lg"].astype(np.float64)
    ng = clip["ng"].astype(np.float64)
    ln = lg - ng
    bounds = split_cycles(ln, rate, cfg["nominal_v"], cfg["nominal_hz"])
    if len(bounds) < 2:
        raise ValueError("The clip is too short to contain a full cycle.")
    cycles = list(zip(bounds[:-1], bounds[1:]))

    if at is not None:
        pos = (at - clip["t0"]) * rate
        if not -rate / cfg["nominal_hz"] <= pos <= len(ln):
            raise ValueError("That moment is outside this event's waveform clip.")
        for i, (a, b) in enumerate(cycles):
            if a <= pos < b:
                return ln, cycles[i]
        return ln, cycles[0] if pos < cycles[0][0] else cycles[-1]

    # cycles whose middle falls inside the event (or the one nearest its start)
    start = (event["t_start"] - clip["t0"]) * rate
    end = (event["t_end"] - clip["t0"]) * rate if event.get("t_end") else len(ln)
    middles = np.array([(a + b) / 2 for a, b in cycles])
    inside = [i for i, m in enumerate(middles) if start <= m <= end]
    if not inside:
        inside = [int(np.argmin(np.abs(middles - start)))]

    def rms(signal, i):
        a, b = cycles[i]
        piece = signal[int(a):max(int(b), int(a) + 1)]
        return float(np.sqrt(np.mean(piece ** 2)))

    kind = event["kind"]
    if kind == "SWELL":
        best = max(inside, key=lambda i: rms(ln, i))
    elif kind == "SPIKE":
        best = max(inside, key=lambda i: float(np.max(np.abs(ln[int(cycles[i][0]):int(cycles[i][1]) + 1]))))
    elif kind == "NG_HIGH":
        best = max(inside, key=lambda i: rms(ng, i))
    else:                                       # SAG, INTERRUPTION
        best = min(inside, key=lambda i: rms(ln, i))
    return ln, cycles[best]


def build_export(event, clip, cfg, extension="abw", at=None):
    """Return (file text, file name) for one event as a single .abw or .csv waveform:
    its worst cycle, or the cycle at `at` (epoch seconds) when given."""
    if extension not in ("abw", "csv"):
        raise ValueError("Export format must be abw or csv.")
    ln, (a, b) = worst_cycle(event, clip, cfg, at)
    cycle = np.interp(np.linspace(a, b, POINTS_PER_CYCLE, endpoint=False), np.arange(len(ln)), ln)
    if at is None:
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(event["t_start"]))
    else:   # name it after the chosen cycle, to the millisecond, so several picks don't collide
        t = clip["t0"] + a / clip["rate"]
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(t)) + f"-{int(t * 1000) % 1000:03d}"
    filename = f"{stamp}_{KIND_NAMES.get(event['kind'], event['kind'])}.{extension}"
    full_scale = cfg.get("asterion_range_v", 200.0) * SQRT2
    return waveform_text(filename, cycle, full_scale), filename

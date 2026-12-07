"""Export a recorded event so the AMETEK Asterion can replay it.

The Asterion's arbitrary waveforms are single cycles of 1024 points. Virtual
Panels (Arbitrary Waveform Generation) saves/loads them as .abw or .csv text:

    <file path>,  \r\n             first line
    0,0\r\n                        then 1024 lines "phase degrees,value"
    0,0.00613507779349364\r\n      degrees = round(i * 360 / 1024) (0..360)
    ...                            value normalized: 1.0 = full-scale peak of the
                                   voltage range (200 V range -> 282.8 V)

A transient list then steps through waveforms with a duration for each step.
So the event's Line-Neutral voltage is:

  1. cut into cycles at rising zero crossings (nominal-length pieces where
     there are no crossings, e.g. during an interruption)
  2. resampled to 1024 points per cycle
  3. grouped: cycles that look alike share one waveform, and runs of the same
     waveform become one step, so the export fits 50 waveforms / 100 steps
"""

import io
import zipfile

import numpy as np

from .config import SQRT2
from .dsp import rising_crossings

POINTS_PER_CYCLE = 1024
MAX_WAVEFORMS = 50              # one Asterion waveform group
MAX_STEPS = 100                 # Asterion transient list length
DEGREES = [round(i * 360 / POINTS_PER_CYCLE) for i in range(POINTS_PER_CYCLE)]   # same rounding as Virtual Panels


def abw_text(name, volts, full_scale_peak, extension="abw"):
    """One waveform in Virtual Panels' .abw/.csv layout (values clipped to +/-1).
    Both extensions have the same content; only the file name on line 1 differs."""
    values = np.clip(np.asarray(volts) / full_scale_peak, -1.0, 1.0)
    lines = [f"{name}.{extension},  "] + [f"{d},{_plain(v)}" for d, v in zip(DEGREES, values)]
    return "\r\n".join(lines) + "\r\n"


def _plain(value):
    """Plain decimal like Virtual Panels writes (no 1e-16 notation, no -0)."""
    text = f"{value:.12f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0", "-") else text


def split_cycles(ln, rate, nominal_v, nominal_hz):
    """Cycle boundaries (fractional sample positions)."""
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


def resample_cycles(ln, bounds):
    index = np.arange(len(ln))
    cycles = [np.interp(np.linspace(a, b, POINTS_PER_CYCLE, endpoint=False), index, ln)
              for a, b in zip(bounds[:-1], bounds[1:])]
    return np.array(cycles), np.diff(bounds)


def group_cycles(cycles, tolerance):
    """Greedy grouping: a cycle joins the first waveform within `tolerance` V RMS."""
    labels, protos = [], []
    for cycle in cycles:
        if protos:
            distance = np.sqrt(np.mean((np.array(protos) - cycle) ** 2, axis=1))
            best = int(np.argmin(distance))
            if distance[best] <= tolerance:
                labels.append(best)
                continue
        protos.append(cycle)
        labels.append(len(protos) - 1)
    steps = []
    for i, label in enumerate(labels):
        if steps and steps[-1][0] == label:
            steps[-1][1].append(i)
        else:
            steps.append((label, [i]))
    return labels, len(protos), steps


def build_export(event, clip, cfg, extension="abw"):
    """Return (zip bytes, file name) for one event; waveforms as .abw or .csv."""
    if extension not in ("abw", "csv"):
        raise ValueError("Export format must be abw or csv.")
    rate = clip["rate"]
    lg = clip["lg"].astype(np.float64)
    ng = clip["ng"].astype(np.float64)
    ln = lg - ng
    nominal_v, nominal_hz = cfg["nominal_v"], cfg["nominal_hz"]
    bounds = split_cycles(ln, rate, nominal_v, nominal_hz)
    if len(bounds) < 2:
        raise ValueError("The clip is too short to contain a full cycle.")
    cycles, _ = resample_cycles(ln, bounds)

    tolerance = 0.005 * nominal_v               # start at 0.5% of nominal (0.6 V at 120 V)
    while True:
        labels, count, steps = group_cycles(cycles, tolerance)
        if count <= MAX_WAVEFORMS and len(steps) <= MAX_STEPS:
            break
        tolerance *= 1.4

    # each waveform = average of the cycles that use it; renumber in order of first use
    order = []
    for label, _ in steps:
        if label not in order:
            order.append(label)
    tag = "E" + event["id"].replace("-", "")[-4:].upper()
    names = {label: f"{tag}_{n + 1:02d}" for n, label in enumerate(order)}
    waveforms = {names[label]: cycles[np.array(labels) == label].mean(axis=0) for label in order}

    # the zip holds only the waveform files, numbered in the order they first occur
    full_scale = cfg.get("asterion_range_v", 200.0) * SQRT2
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, wave in waveforms.items():
            archive.writestr(f"{name}.{extension}", abw_text(name, wave, full_scale, extension))
    return buffer.getvalue(), f"asterion_{event['kind'].lower()}_{event['id']}_{extension}.zip"
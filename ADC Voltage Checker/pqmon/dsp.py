"""Signal processing thread.

For every block of samples from the source:
  1. convert codes to real volts:  L-G = CH0 * ratio_l,  N-G = CH1 * ratio_n,
     Line-Neutral = L-G - N-G  (correct on wall power and on a floating Asterion)
  2. frequency from rising zero crossings of L-N (interpolated between samples)
  3. RMS over one cycle, refreshed every half cycle (like IEC 61000-4-30 Urms(1/2))
  4. event detection with hysteresis: SAG / SWELL / INTERRUPTION / BROWNOUT on
     L-N RMS, SPIKE on instantaneous L-N, NG_HIGH on neutral-ground RMS,
     DISTORTION on the wave's shape (cycle-to-cycle change and THD)
  5. full-rate clip around events (2 s before, 2 s after the last one ends)
  6. decimated continuous recording (~600 samples/s) + 50 ms summaries

Where it sits: sources.py puts (codes, missed, wall, mono) blocks on a queue ->
this thread -> storage.put() hands events, clips and 1 s chunks to the SQLite
writer thread (storage.py). web.py reads the live values through the
Processor methods at the bottom, which take the same lock as the processing.

Every sample gets a "global index": 0 for the first sample after start, +1 per
sample. Events, clips and chunks are positioned with it and only turned into
wall-clock time at the end (see Processor.wall).
"""

import collections
import logging
import queue
import threading
import time
import uuid
from datetime import datetime

import numpy as np

from . import logs
from .config import (CONTINUOUS_TARGET_HZ, DISTORTION_HOLD_SECONDS, FREQ_MAX_HZ, FREQ_MIN_HZ,
                     MAX_CLIP_SECONDS, POST_EVENT_SECONDS, PRE_EVENT_SECONDS, SPIKE_HOLD_SECONDS,
                     SQRT2, SUMMARY_SECONDS, THD_CYCLES, THD_MAX_HARMONIC, TREND_SECONDS,
                     VOLTS_PER_CODE, WARMUP_SECONDS)



# ==============================================================================
# helpers shared with the playback/export code
#
# Whole-array versions of the live measurements, run on a stored waveform
# (web.py for the player charts, asterion.py to cut cycles). The live thread
# does the same work block by block in Processor._frequency/_rms_steps.
# ==============================================================================

def rising_crossings(signal, hysteresis):
    """Fractional sample positions where `signal` rises through 0.

    A crossing only counts after the signal has been below -hysteresis since the
    previous one, so noise around zero can't make extra crossings.

    Returns a float array; 12.3 means 30 % of the way from sample 12 to sample 13.
    Callers pass 5 % of the nominal peak as `hysteresis`.
    """
    signal = np.asarray(signal, dtype=np.float64)
    below = signal < -hysteresis
    # numpy: compare each sample with the next one at once; +1 gives the index of
    # the first sample at or above zero
    candidates = np.flatnonzero((signal[:-1] < 0) & (signal[1:] >= 0)) + 1
    result = []
    armed = False                               # True once the signal went below -hysteresis
    last = 0                                    # index of the last accepted crossing
    for c in candidates:
        if not armed and below[last:c].any():
            armed = True
        if armed:
            # linear interpolation between the two samples either side of zero
            a, b = signal[c - 1], signal[c]
            result.append(c - 1 + (-a / (b - a) if b != a else 0.0))
            armed = False
            last = c
    return np.array(result)


def half_cycle_rms(signal, rate, nominal_hz):
    """(times_s, rms) of one-cycle windows stepped every half cycle.

    Same measurement as the live RMS (one nominal cycle, refreshed every half
    cycle). times_s is the end of each window, in seconds from the first sample.
    """
    n = max(4, int(round(rate / nominal_hz)))  # samples in one nominal cycle
    step = max(1, n // 2)
    signal = np.asarray(signal, dtype=np.float64)
    if len(signal) < n:
        return np.array([]), np.array([])
    # running-sum trick: csum[k] = sum of squares of the first k samples, so the
    # sum over any window [e-n, e) is csum[e] - csum[e-n]; no loop over windows
    csum = np.concatenate([[0.0], np.cumsum(signal * signal)])
    ends = np.arange(n, len(signal) + 1, step)
    # np.maximum(..., 0): float rounding in the subtraction can give a tiny negative
    rms = np.sqrt(np.maximum(csum[ends] - csum[ends - n], 0) / n)
    return ends / rate, rms


def cycle_frequencies(signal, rate, nominal_v):
    """(times_s, Hz) for each cycle between rising zero crossings.

    Each value is timed at the crossing that ends its cycle. Values outside
    FREQ_MIN_HZ..FREQ_MAX_HZ (noise, interruptions) are dropped.
    """
    crossings = rising_crossings(signal, 0.05 * nominal_v * SQRT2)
    if len(crossings) < 2:
        return np.array([]), np.array([])
    freq = rate / np.diff(crossings)
    keep = (freq > FREQ_MIN_HZ) & (freq < FREQ_MAX_HZ)
    return crossings[1:][keep] / rate, freq[keep]


def thd_percent(signal, period):
    """Total harmonic distortion (%) of `signal`, which should span whole cycles.

    period is the cycle length in samples (fractional is fine). Each harmonic's
    amplitude is found by correlating the signal with a sine/cosine at that
    frequency (one DFT bin per harmonic). Harmonics up to THD_MAX_HARMONIC are
    used, or fewer if they would come too close to half the sample rate.
    THD = RMS of harmonics 2..N / fundamental. None if there is no fundamental.
    """
    signal = np.asarray(signal, dtype=np.float64)
    top = min(THD_MAX_HARMONIC, int(0.45 * period))   # stay below ~0.9 x Nyquist
    if top < 2 or len(signal) < period:
        return None
    k = np.arange(1, top + 1)[:, None]
    t = np.arange(len(signal))[None, :]
    # amplitude of each harmonic: |sum x * e^(-j 2 pi k t / period)| * 2 / N
    amplitude = np.abs(np.exp(-2j * np.pi * k * t / period) @ (signal - signal.mean())) * 2 / len(signal)
    if amplitude[0] <= 0:
        return None
    return float(100.0 * np.sqrt(np.sum(amplitude[1:] ** 2)) / amplitude[0])


SHAPE_HARMONICS = 25                    # shape check looks at harmonics 2..25 (1.5 kHz at 60 Hz)


def shape_change_percent(cycle, previous, harmonics=SHAPE_HARMONICS):
    """How different two cycles look (%), ignoring their size and timing.

    Both cycles must be the same number of points, each from one rising zero
    crossing to the next. Each one's harmonics 2..`harmonics` are taken relative
    to its own fundamental (size and phase), so a rise or fall in voltage (a
    brownout) gives ~0 %, while a notch, flat top, clipped peak or ringing gives
    a large value. Harmonics above that are left out: they are mostly noise
    (about 1 % of the reading on the real ADC), which would otherwise make
    identical cycles look different. 0 % = identical shape. None if either
    cycle has no fundamental.
    """
    a = np.fft.rfft(previous)[1:harmonics + 1]
    b = np.fft.rfft(cycle)[1:harmonics + 1]
    if abs(a[0]) <= 0 or abs(b[0]) <= 0:
        return None
    # the change in harmonic content, as % of the fundamental
    return float(100.0 * np.sqrt(np.sum(np.abs(b[1:] / b[0] - a[1:] / a[0]) ** 2)))


class Ring:
    """Fixed-size circular buffer of float32 rows addressed by global sample index.

    Holds the newest `capacity` samples. Callers ask for global indexes
    (start, stop) and never deal with the wrap-around position themselves.
    The Processor uses it for the clip pre-event history, the scope view,
    the RMS windows and calibration.
    """

    def __init__(self, capacity, columns):
        self.capacity = int(capacity)
        self.buf = np.zeros((self.capacity, columns), dtype=np.float32)
        self.end = 0                       # global index of the next sample

    def append(self, rows):
        """Add rows at the end, overwriting the oldest ones."""
        n = len(rows)
        if n >= self.capacity:
            # more rows than fit: keep only the last `capacity`, each at its usual slot
            self.end += n
            self.buf[np.arange(self.end - self.capacity, self.end) % self.capacity] = rows[-self.capacity:]
            return
        # normal case: write up to the end of the buffer, then wrap the rest to the start
        pos = self.end % self.capacity
        first = min(n, self.capacity - pos)
        self.buf[pos:pos + first] = rows[:first]
        self.buf[:n - first] = rows[first:]
        self.end += n

    def get(self, start, stop):
        """Rows for global indexes start..stop-1, clipped to what is still held.

        Always returns a copy (numpy index arrays copy), so the caller can use
        it after releasing the Processor lock.
        """
        start = max(start, self.end - self.capacity, 0)
        stop = min(stop, self.end)
        if stop <= start:
            return self.buf[:0].copy()     # empty, but with the right number of columns
        return self.buf[np.arange(start, stop) % self.capacity]


def new_id():
    """Unique id for an event or clip: local start time + 4 random hex digits."""
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


# ==============================================================================
# processing thread
#
# One Processor runs one thread (_run) that takes sample blocks from the
# source queue and does all the steps in the module docstring. The web thread
# calls live(), scope(), trend_rows(), measured_ln_rms() etc. at the same time,
# so everything they read is touched only while holding self.lock.
# Database writes go through storage.put(), which never blocks, so a slow SD
# card can't stall the sampling.
# ==============================================================================

class Processor:
    """Live measurements, event detection, clips and continuous recording."""

    def __init__(self, settings, storage, source):
        self.settings = settings
        self.storage = storage
        self.source = source
        self.lock = threading.Lock()                # processing thread <-> web thread
        self.nominal_rate = float(source.rate_hz)
        self.rate = self.nominal_rate               # replaced by the measured rate (see _timebase)
        # 4 s of history: enough for the 2 s before an event that a new clip starts with
        self.ring = Ring(self.nominal_rate * (PRE_EVENT_SECONDS + 2.0), 2)   # L-G, N-G volts
        self.error = None
        self.started = time.time()
        self._thread = None
        self._stop = threading.Event()
        # private copy of the settings, refreshed only when settings.version changes
        self._cfg = settings.snapshot()
        self._cfg_version = settings.version

        # timebase: sample index -> wall clock, and the measured sample rate
        self._anchor = None                         # (index, wall time)
        self._rate_points = collections.deque()     # (monotonic, index)
        # frequency
        self._crossing_last = None                  # global fractional index of last crossing
        self._armed = False                         # went below -hysteresis since the last crossing
        self._prev_ln = 0.0                         # last L-N sample of the previous block
        self._periods = collections.deque(maxlen=10)    # last 10 cycle lengths, in samples
        self.frequency = None
        # RMS every half cycle
        self._next_rms = None                       # global index where the next RMS window ends
        self.v_ln = self.v_lg = self.v_ng = None
        # wave shape (DISTORTION)
        self.thd = None                             # latest THD %, over THD_CYCLES cycles
        self.shape = None                           # latest cycle-to-cycle shape change %
        self._next_thd = None                       # global index where the next THD window ends
        # no shape/THD checks before this index: a sag, swell, interruption or spike
        # still inside the windows they look at would read as distortion
        self._quiet_until = 0
        self._distortion_last = 0                   # global index of the last misshapen cycle
        self._gap_last = -1                         # global index just after the last lost-sample filler
        # brownout: index where the RMS last went below brownout_pct (None = not below)
        self._under_since = None
        # events
        # one slot per independent detector, so e.g. a spike can happen during a sag;
        # the V slot holds one SAG/SWELL/INTERRUPTION/BROWNOUT at a time
        self.active = {}                            # slot ('V', 'SPIKE', 'NG', 'D') -> event dict
        self._spike_last = 0                        # global index of the last sample over the spike limit
        self._counts_day = None
        self.counts = {}                            # today's events per kind
        self.capture = None                         # full-rate clip being collected (see _ensure_capture)
        # summaries and recording
        self._next_summary = None                   # global index of the next 50 ms summary
        self._bucket = []                           # L-N RMS values since the last summary
        self.trend = collections.deque(maxlen=int(TREND_SECONDS / SUMMARY_SECONDS))   # live 10-minute charts
        self._chunk_summary = []                    # summaries waiting to be stored with the next chunk
        # recording averages each group of `decim` samples into one,
        # e.g. 8000 samples/s / 13 -> ~615 samples/s
        self._decim = max(1, int(round(self.nominal_rate / CONTINUOUS_TARGET_HZ)))
        self._decim_rest = np.zeros((0, 2), dtype=np.float32)   # leftover samples, fewer than `decim`
        self._chunk_parts = []                      # decimated samples waiting for a full 1 s chunk
        self._chunk_count = 0
        self._chunk_start = 0                      # global index of the chunk's first raw sample

    # ---------------------------------------------------------------- thread
    def start(self):
        """Load today's event counts and the recent trend, then start the thread."""
        self._load_today_counts()
        try:                                       # show the last 10 minutes again after a restart
            now = time.time()
            self.trend.extend(self.storage.summary_rows(now - TREND_SECONDS, now))
        except Exception:
            logging.exception("Could not reload the recent trend")
        self._thread = threading.Thread(target=self._run, name="processor", daemon=True)
        self._thread.start()

    def stop(self):
        """Stop the thread, then close any open events and store the open clip
        so nothing in progress is lost at shutdown."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        with self.lock:
            for slot in list(self.active):
                self._end_event(slot, self.ring.end)
            if self.capture:
                self._finalize_capture(self.ring.end)

    def _run(self):
        """Thread loop: take each block from the source queue and process it.

        Errors are shown on the web pages (self.error) and logged, and the loop
        keeps going, so one bad block doesn't stop the monitor.
        """
        while not self._stop.is_set():
            try:
                codes, missed, wall, mono = self.source.queue.get(timeout=1.0)
            except queue.Empty:
                if not self.source.alive():
                    self.error = self.source.error or "Sample source stopped."
                continue
            try:
                self._process(codes, missed, wall, mono)
                self.error = None
            except Exception as exc:
                self.error = f"Processing error: {exc}"
                logging.exception("Processing error")
                time.sleep(0.5)

    # ---------------------------------------------------------------- per block
    def _process(self, codes, missed, wall, mono):
        """Run one block of raw ADC codes through every processing step.

        codes: int32 (n, 3) from the source; missed: samples lost just before it;
        wall / mono: time.time() and time.monotonic() when the block was queued.
        """
        # re-read the settings only when the Settings page saved a change
        if self.settings.version != self._cfg_version:
            self._cfg = self.settings.snapshot()
            self._cfg_version = self.settings.version
        cfg = self._cfg
        # code -> volts at the ADC pin (VOLTS_PER_CODE) -> real volts (divider ratio)
        lg = codes[:, 0] * (VOLTS_PER_CODE * cfg["ratio_l"])
        ng = codes[:, 1] * (VOLTS_PER_CODE * cfg["ratio_n"])
        rows = np.column_stack([lg, ng]).astype(np.float32)
        filler = 0
        if missed:
            # keep the sample count honest: hold the last value over lost samples
            # (at most 1 s of filler), so sample indexes keep matching real time
            filler = min(missed, int(self.rate))
            hold = np.repeat(self.ring.get(self.ring.end - 1, self.ring.end) if self.ring.end else rows[:1],
                             filler, axis=0)
            rows = np.concatenate([hold, rows])
        # everything below changes state the web thread reads, so it runs under the lock.
        # The order matters: _rms_steps and _spikes may start an event (and a clip)
        # that _feed_capture then fills in the same block.
        with self.lock:
            start = self.ring.end
            if filler:
                # the held values are flat, not real waveform: shape/THD skip them
                self._gap_last = start + filler
            self.ring.append(rows)
            end = self.ring.end
            self._timebase(end, wall, mono)
            ln = rows[:, 0].astype(np.float64) - rows[:, 1]
            self._frequency(ln, start, cfg)
            self._rms_steps(end, cfg)
            self._spikes(ln, start, end, cfg)
            self._thd_steps(end, cfg)
            self._summaries(end)
            self._record(rows)
            self._feed_capture(end)

    def _timebase(self, end, wall, mono):
        """Keep the sample-index -> wall-clock mapping and the measured rate.

        Timestamps come from counting samples, not from when blocks arrive
        (queueing makes arrival times jittery). The real sample rate is a little
        off nominal, so it is measured over the last 20-120 s and used instead.
        """
        # one (monotonic time, index) point per second, last 2 minutes kept
        if not self._rate_points or mono - self._rate_points[-1][0] >= 1.0:
            self._rate_points.append((mono, end))
            while mono - self._rate_points[0][0] > 120:
                self._rate_points.popleft()
            t0, i0 = self._rate_points[0]
            # need 20 s of history; a result more than 5 % off nominal is ignored as bogus
            if mono - t0 >= 20 and self._anchor is not None:
                measured = (end - i0) / (mono - t0)
                if abs(measured / self.nominal_rate - 1) < 0.05:
                    # re-anchor first so timestamps stay continuous when the rate changes
                    self._anchor = (end, self.wall(end))
                    self.rate = measured
        if self._anchor is None or abs(self.wall(end) - wall) > 0.25:
            self._anchor = (end, wall)              # start, or the Pi clock was changed

    def wall(self, index):
        """Wall-clock time (epoch seconds) of a global sample index."""
        anchor_index, anchor_wall = self._anchor
        return anchor_wall + (index - anchor_index) / self.rate

    def _frequency(self, ln, start, cfg):
        """Update self.frequency from the rising zero crossings in this block of L-N.

        Same rule as rising_crossings(), but it carries its state (_armed,
        _prev_ln, _crossing_last) from block to block so a cycle may span blocks.
        The result is the average of the last 10 valid cycle lengths.
        """
        hysteresis = 0.05 * cfg["nominal_v"] * SQRT2      # 5 % of the nominal peak
        # prepend the previous block's last sample so a crossing right at the block
        # boundary is seen; signal[k] is global index start - 1 + k
        signal = np.concatenate([[self._prev_ln], ln])
        below = signal < -hysteresis
        candidates = np.flatnonzero((signal[:-1] < 0) & (signal[1:] >= 0)) + 1
        last = 0
        for c in candidates:
            self._armed = self._armed or bool(below[last:c].any())
            if not self._armed:
                continue
            a, b = signal[c - 1], signal[c]
            crossing = start - 1 + (c - 1) + (-a / (b - a) if b != a else 0.0)
            if self._crossing_last is not None:
                hz = self.rate / (crossing - self._crossing_last)
                if FREQ_MIN_HZ < hz < FREQ_MAX_HZ:     # ignore impossible periods (noise, dropouts)
                    self._periods.append(crossing - self._crossing_last)
            self._crossing_last = crossing
            self._armed = False
            last = c
        # remember whether the tail of this block already went low enough
        self._armed = self._armed or bool(below[last:].any())
        self._prev_ln = float(ln[-1])
        end = start + len(ln)
        # no crossing for half a second (e.g. an interruption): no frequency, start over
        if self._crossing_last is None or end - self._crossing_last > 0.5 * self.rate:
            self.frequency = None
            self._periods.clear()
        elif self._periods:
            # samples/s divided by the average cycle length in samples
            self.frequency = self.rate * len(self._periods) / sum(self._periods)

    def _rms_steps(self, end, cfg):
        """Compute every RMS value whose window ended in this block and run the
        voltage and neutral-ground detectors on each.

        The window is one nominal cycle and moves on by half a cycle each time
        (like IEC 61000-4-30 Urms(1/2)): one full cycle gives a stable RMS of a
        sine wave, and the half-cycle step gives a new value every ~8 ms at 60 Hz.
        """
        n = max(8, int(round(self.rate / cfg["nominal_hz"])))   # samples in one nominal cycle
        step = max(1, n // 2)
        if self._next_rms is None:
            self._next_rms = n
        # warm-up: no events for the first WARMUP_SECONDS of samples, so start-up
        # readings don't log as events
        warm = WARMUP_SECONDS * self.rate
        while self._next_rms <= end:
            p = self._next_rms
            window = self.ring.get(p - n, p).astype(np.float64)
            if len(window) == n:                    # skip windows the ring no longer fully holds
                lg, ng = window[:, 0], window[:, 1]
                self.v_ln = float(np.sqrt(np.mean((lg - ng) ** 2)))
                self.v_lg = float(np.sqrt(np.mean(lg ** 2)))
                self.v_ng = float(np.sqrt(np.mean(ng ** 2)))
                self._bucket.append(self.v_ln)
                if p > warm:
                    self._detect_voltage(p, cfg)
                    self._detect_neutral(p, cfg)
                    self._detect_shape(p, cfg)
            self._next_rms += step

    def _thd_steps(self, end, cfg):
        """Update self.thd every THD_CYCLES cycles from the last THD_CYCLES measured
        cycles of L-N, and feed it to the distortion detector.

        Uses the measured period (not nominal), so the window holds whole cycles
        and the harmonics don't smear. No frequency (e.g. interruption) -> no THD.
        """
        period = self.rate / self.frequency if self.frequency else None
        if self._next_thd is None:
            self._next_thd = end
        while self._next_thd <= end:
            p = self._next_thd
            self._next_thd += int(THD_CYCLES * self.rate / cfg["nominal_hz"])
            if period is None:
                self.thd = None
                continue
            n = int(round(THD_CYCLES * period))
            window = self.ring.get(p - n, p).astype(np.float64)
            if len(window) < n:
                continue
            self.thd = thd_percent(window[:, 0] - window[:, 1], period)
            # a window with filler for lost samples in it is shown but not acted on
            if p > WARMUP_SECONDS * self.rate and self._gap_last < p - n:
                self._update_distortion(p, cfg)

    # ---------------------------------------------------------------- events
    # Detectors run on each new RMS value (voltage, neutral) or each block (spikes).
    # An event is a dict in self.active[slot] while it lasts; _start_event and
    # _end_event send it to storage, the daily log and the live pages.
    def _detect_voltage(self, index, cfg):
        """SAG / SWELL / INTERRUPTION on the L-N RMS, as % of nominal.

        Starts when RMS crosses a limit; ends only when it is back inside the
        normal band by hysteresis_pct (e.g. a sag at 90 % ends at 92 %), so a
        voltage hovering on the limit doesn't log a stream of tiny events.
        """
        pct = 100.0 * self.v_ln / cfg["nominal_v"]
        long_enough = int(cfg["brownout_s"] * self.rate)
        event = self.active.get("V")
        if event is None:
            # no event yet: lowest band wins (interruption < sag < normal < swell)
            kind = ("INTERRUPTION" if pct < cfg["interruption_pct"] else
                    "SAG" if pct < cfg["sag_pct"] else
                    "SWELL" if pct > cfg["swell_pct"] else None)
            if kind:
                self._under_since = None
                self._start_event("V", kind, index, pct, self.v_ln, cfg)
                return
            # mild brownout: below brownout_pct (but above the sag limit) for brownout_s.
            # The event is dated from when the voltage first went low. Its clip can
            # only reach a few seconds back (what the ring holds); the continuous
            # recording has the rest.
            if pct >= cfg["brownout_pct"]:
                self._under_since = None
            elif self._under_since is None:
                self._under_since = index
            elif index - self._under_since >= long_enough:
                self._start_event("V", "BROWNOUT", index, pct, self.v_ln, cfg, since=self._under_since)
                self._under_since = None
            return
        event["min_pct"] = min(event["min_pct"], pct)
        event["max_pct"] = max(event["max_pct"], pct)
        # a sag or brownout that keeps falling below the interruption limit becomes one
        # event of kind INTERRUPTION (never back); start time and clip stay the same.
        # A sag that lasts brownout_s becomes a BROWNOUT the same way.
        if event["kind"] in ("SAG", "BROWNOUT") and pct < cfg["interruption_pct"]:
            self._rename(event, "INTERRUPTION")
        elif event["kind"] == "SAG" and index - event["_index"] >= long_enough:
            self._rename(event, "BROWNOUT")
        hysteresis = cfg["hysteresis_pct"]
        # SAG and INTERRUPTION end once above the sag limit + hysteresis, BROWNOUT once
        # above the brownout limit + hysteresis. Jumping straight from sag to swell
        # (or back) ends this event here; the new one starts on the next RMS step.
        if event["kind"] == "SWELL":
            event["worst_v"] = max(event["worst_v"], self.v_ln)
            done = pct <= cfg["swell_pct"] - hysteresis
        else:
            event["worst_v"] = min(event["worst_v"], self.v_ln)
            limit = cfg["brownout_pct"] if event["kind"] == "BROWNOUT" else cfg["sag_pct"]
            done = pct >= limit + hysteresis
        if done:
            self._end_event("V", index)

    def _detect_neutral(self, index, cfg):
        """NG_HIGH when neutral-ground RMS is above ng_warn_v.

        Its hysteresis is fixed: it ends below 80 % of the warning level
        (hysteresis_pct is not used here).
        """
        event = self.active.get("NG")
        if event is None:
            if self.v_ng > cfg["ng_warn_v"]:
                self._start_event("NG", "NG_HIGH", index, None, self.v_ng, cfg)
            return
        event["worst_v"] = max(event["worst_v"], self.v_ng)
        if self.v_ng < 0.8 * cfg["ng_warn_v"]:
            self._end_event("NG", index)

    def _detect_shape(self, index, cfg):
        """Compare the last complete cycle of L-N with the cycle before it
        (see shape_change_percent).

        Each cycle is cut at its own rising zero crossings and both are stretched
        to 256 points, so a change in frequency from one cycle to the next (a
        lab source, a generator) doesn't read as a change in shape.
        Only cycles that ended at least two cycles before `index` are checked, so
        that when a sag, swell or interruption starts in one, the RMS (which lags
        up to a cycle) has already caught it and the quiet time (see _quiet) has
        begun: a sudden voltage step changes the shape too, but it is already
        logged as that event. Skipped in the quiet time, when there is no
        frequency, and when the two cycles hold filler for lost samples.
        """
        if not self.frequency or index < self._quiet_until:
            return
        n = int(round(self.rate / self.frequency))            # samples in a cycle, roughly
        stop = index - 2 * n
        first = stop - int(3.5 * n)                           # room for two whole cycles
        if self._gap_last >= first:
            return
        window = self.ring.get(first, stop).astype(np.float64)
        if len(window) < stop - first:
            return
        ln = window[:, 0] - window[:, 1]
        if np.sqrt(np.mean(ln ** 2)) < 0.1 * cfg["nominal_v"]:
            return
        crossings = rising_crossings(ln, 0.05 * cfg["nominal_v"] * SQRT2)
        if len(crossings) < 3:
            return
        a, b, c = crossings[-3:]                              # previous cycle a..b, this cycle b..c
        samples = np.arange(len(ln))
        previous = np.interp(np.linspace(a, b, 256, endpoint=False), samples, ln)
        cycle = np.interp(np.linspace(b, c, 256, endpoint=False), samples, ln)
        # fewer harmonics if the sample rate can't resolve 25 (e.g. the 1 kHz Python reader)
        top = max(2, min(SHAPE_HARMONICS, int(0.45 * (c - b))))
        self.shape = shape_change_percent(cycle, previous, top)
        if self.shape is not None and self.shape > cfg["shape_pct"]:
            self._distortion_last = first + int(c)
            if "D" not in self.active:
                self._start_event("D", "DISTORTION", first + int(b), None, None, cfg)
        self._update_distortion(index, cfg)

    def _quiet(self, index, cfg):
        """No shape or THD checks for 2 x THD_CYCLES + 2 cycles after `index`.

        Called when a sag/swell/interruption/brownout starts or ends and at each
        spike: the step or spike has to leave the THD window and the 10-cycle
        frequency average (which sets the THD window) before distortion is
        measured again. Distortion during a long sag or brownout is still caught.
        """
        cycle = self.rate / cfg["nominal_hz"]
        self._quiet_until = max(self._quiet_until, index + int((2 * THD_CYCLES + 2) * cycle))

    def _update_distortion(self, index, cfg):
        """Start, update or end the DISTORTION event from the latest shape and THD.

        High THD only counts outside the quiet time (a voltage step or spike adds
        harmonics for a moment). The event ends once no misshapen cycle has been
        seen for DISTORTION_HOLD_SECONDS and THD is back under 90 % of its limit.
        max_pct holds the worst shape change, thd_pct the worst THD.
        """
        thd_high = self.thd is not None and self.thd > cfg["thd_pct"] and index >= self._quiet_until
        event = self.active.get("D")
        if event is None:
            if not thd_high:
                return
            event = self._start_event("D", "DISTORTION", index, None, None, cfg)
        if self.shape is not None:
            event["max_pct"] = max(event["max_pct"] or 0.0, self.shape)
        if self.thd is not None:
            event["thd_pct"] = max(event["thd_pct"] or 0.0, self.thd)
        thd_ok = self.thd is None or self.thd < 0.9 * cfg["thd_pct"]
        if not thd_ok:
            self._distortion_last = max(self._distortion_last, index)   # still distorted now
        elif index - self._distortion_last > DISTORTION_HOLD_SECONDS * self.rate:
            self._end_event("D", max(self._distortion_last, event["_index"]) + 1)

    def _spikes(self, ln, start, end, cfg):
        """SPIKE when any instantaneous |L-N| sample exceeds spike_pct of the nominal peak.

        Checked on raw samples, not RMS, because a spike a few samples long
        barely moves a one-cycle RMS. Spikes less than SPIKE_HOLD_SECONDS apart
        are one event: it ends only after a whole block with no sample over the
        limit and at least SPIKE_HOLD_SECONDS since the last one. The end time
        is just after the last sample over the limit.
        """
        if end <= WARMUP_SECONDS * self.rate:
            return
        limit = cfg["spike_pct"] / 100.0 * cfg["nominal_v"] * SQRT2   # nominal peak = RMS x sqrt 2
        over = np.flatnonzero(np.abs(ln) > limit)   # indexes (within this block) over the limit
        if len(over):
            peak = float(np.max(np.abs(ln[over])))
            pct = 100.0 * peak / (cfg["nominal_v"] * SQRT2)
            event = self.active.get("SPIKE")
            if event is None:
                event = self._start_event("SPIKE", "SPIKE", start + int(over[0]), pct, peak, cfg)
            event["max_pct"] = max(event["max_pct"], pct)
            event["worst_v"] = max(event["worst_v"], peak)
            self._spike_last = start + int(over[-1])
            self._quiet(self._spike_last, cfg)
        elif "SPIKE" in self.active and end - self._spike_last > SPIKE_HOLD_SECONDS * self.rate:
            self._end_event("SPIKE", self._spike_last + 1)

    def _start_event(self, slot, kind, index, pct, volts, cfg, since=None):
        """Open an event at global sample `index` and return its dict.

        `since` dates the event earlier than `index` (a brownout is only known
        once it has lasted brownout_s); the clip still starts around `index`.

        Also starts (or joins) the full-rate clip, counts it for today, shows it
        on the live pages and queues an "event_start" row for the database.
        Keys starting with "_" are internal and never leave this class.
        """
        capture = self._ensure_capture(index)
        since = index if since is None else since
        event = {
            "id": new_id(), "kind": kind, "start": self.wall(since), "end": None, "duration_s": None,
            "min_pct": pct, "max_pct": pct, "worst_v": volts, "nominal_v": cfg["nominal_v"],
            "clip_id": capture["id"], "clip_offset_s": (since - capture["start"]) / self.rate,
            "thd_pct": None, "_index": since,
        }
        self.active[slot] = event
        if slot == "V":
            self._quiet(index, cfg)
        self._count(kind)
        self.storage.put("event_start", self._public(event))
        return event

    def _end_event(self, slot, index):
        """Close the event in `slot` at global sample `index`.

        Stores the final values, writes it to the daily log, and makes the open
        clip run on until POST_EVENT_SECONDS after this end.
        """
        event = self.active.pop(slot)
        if slot == "V":
            self._quiet(index, self._cfg)
        event["end"] = self.wall(index)
        event["duration_s"] = (index - event["_index"]) / self.rate
        record = self._public(event)
        self.storage.put("event_end", record)
        logs.log_event({"event": f"{event['kind']} detected", **record})
        if self.capture:
            # max(): with overlapping events the clip ends after the latest one
            self.capture["post_until"] = max(self.capture["post_until"] or 0,
                                             index + int(POST_EVENT_SECONDS * self.rate))

    @staticmethod
    def _public(event):
        """The event without its internal "_" keys (what storage and the web get)."""
        return {k: v for k, v in event.items() if not k.startswith("_")}

    def _rename(self, event, kind):
        """Change an open event's kind (sag -> interruption/brownout) and today's counts."""
        left = self.counts.get(event["kind"], 0) - 1
        if left > 0:
            self.counts[event["kind"]] = left
        else:
            self.counts.pop(event["kind"], None)
        event["kind"] = kind
        self._count(kind)

    def _count(self, kind):
        """Add one to today's count for `kind`, starting fresh after midnight."""
        today = datetime.now().date()
        if today != self._counts_day:
            self._counts_day, self.counts = today, {}
        self.counts[kind] = self.counts.get(kind, 0) + 1

    def active_event_ids(self):
        """Ids of events still in progress (web thread: these are never deleted)."""
        with self.lock:
            return [e["id"] for e in self.active.values()]

    def forget_deleted_events(self):
        """After events were deleted from storage: recount today's events."""
        self._load_today_counts()

    def _load_today_counts(self):
        """Read today's event counts from the database (at start and after a delete)."""
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        try:
            self.counts = self.storage.count_events_since(midnight)
        except Exception:
            logging.exception("Could not read today's event counts")
        self._counts_day = datetime.now().date()

    # ---------------------------------------------------------------- clips
    # A clip ("capture") is the full-rate L-G/N-G waveform around one or more
    # events: from PRE_EVENT_SECONDS before the first event starts to
    # POST_EVENT_SECONDS after the last one ends. Events that overlap or follow
    # within that time share one clip. The pre-event part is already in the ring
    # when the event starts, which is why the ring holds 4 s.
    def _ensure_capture(self, index):
        """The open clip, or a new one starting PRE_EVENT_SECONDS before `index`
        (or as far back as the ring still holds)."""
        if self.capture is None:
            first = max(index - int(PRE_EVENT_SECONDS * self.rate), self.ring.end - self.ring.capacity, 0)
            # start / written are global sample indexes; written = next one to copy
            self.capture = {"id": new_id(), "start": first, "written": first, "parts": [],
                            "post_until": None, "truncated": False}
        return self.capture

    def _feed_capture(self, end):
        """Copy the new samples from the ring into the open clip and close the clip
        when it is long enough."""
        capture = self.capture
        if capture is None:
            return
        if capture["written"] < end:
            capture["parts"].append(self.ring.get(capture["written"], end))
            capture["written"] = end
        if end - capture["start"] >= MAX_CLIP_SECONDS * self.rate:
            # length cap: store what we have. An event still running keeps its clip_id
            # but no new clip starts until the next event; the continuous recording
            # still covers the rest.
            capture["truncated"] = bool(self.active)
            self._finalize_capture(end)
        elif not self.active and capture["post_until"] is not None and end >= capture["post_until"]:
            # all events over and the post-event time has passed
            self._finalize_capture(capture["post_until"])

    def _finalize_capture(self, stop):
        """Queue the open clip for the database, cut at global index `stop`."""
        capture, self.capture = self.capture, None
        if not capture["parts"]:
            return
        # the last block may run past `stop`; trim it (keep at least one sample)
        data = np.concatenate(capture["parts"])[: max(1, stop - capture["start"])]
        self.storage.put("clip", {
            "id": capture["id"], "t0": self.wall(capture["start"]), "rate": self.rate,
            "lg": data[:, 0], "ng": data[:, 1], "truncated": capture["truncated"],
        })

    # ---------------------------------------------------------------- recording
    # Two things are stored all the time, not just around events:
    #   summaries: every 50 ms (wall time, min L-N RMS, max L-N RMS, Hz, N-G RMS),
    #              for the live trend charts and the playback timeline
    #   chunks:    1 s of decimated L-G/N-G waveform (~600 samples/s) plus the
    #              summaries made since the previous chunk, one database row each
    def _summaries(self, end):
        """Add a summary row for every 50 ms of samples that ended in this block.

        Min/max are over the half-cycle RMS values in that 50 ms, so a short sag
        still shows on a zoomed-out chart. Frequency and N-G are the latest values.
        """
        step = int(round(SUMMARY_SECONDS * self.rate))
        if self._next_summary is None:
            self._next_summary = end + step
        while self._next_summary <= end:
            # no new RMS value in this interval: repeat the last one
            values = self._bucket or ([self.v_ln] if self.v_ln is not None else [])
            self._bucket = []
            if values:
                row = (self.wall(self._next_summary), min(values), max(values),
                       self.frequency if self.frequency is not None else float("nan"),
                       self.v_ng if self.v_ng is not None else float("nan"))
                self.trend.append(row)
                self._chunk_summary.append(row)
            self._next_summary += step

    def _record(self, rows):
        """Average blocks of `decim` samples and store 1-second chunks.

        Averaging (rather than just keeping every `decim`-th sample) acts as a
        simple low-pass filter, which reduces aliasing of content too fast for
        ~600 samples/s. Short spikes are flattened here; the full-rate clips keep them.
        """
        # samples left over from the last block (fewer than `decim`) go first,
        # so no sample is skipped
        data = np.concatenate([self._decim_rest, rows])
        usable = len(data) - len(data) % self._decim
        self._decim_rest = data[usable:]
        if not usable:
            return
        # numpy: view as (groups, decim, 2 channels) and average within each group
        decimated = data[:usable].reshape(-1, self._decim, 2).mean(axis=1)
        self._chunk_parts.append(decimated)
        self._chunk_count += len(decimated)
        rate = self.rate / self._decim
        per_chunk = max(1, int(round(rate)))          # decimated samples in ~1 s
        while self._chunk_count >= per_chunk:
            joined = np.concatenate(self._chunk_parts)
            chunk, rest = joined[:per_chunk], joined[per_chunk:]
            self._chunk_parts, self._chunk_count = [rest], len(rest)
            self.storage.put("chunk", {
                "t0": self.wall(self._chunk_start), "rate": rate,
                "lg": chunk[:, 0], "ng": chunk[:, 1], "summary": self._chunk_summary,
            })
            self._chunk_summary = []
            self._chunk_start += per_chunk * self._decim

    # ---------------------------------------------------------------- live data for the web pages
    # Called from the web thread (web.py), so each reads the shared state under
    # the lock. trend_rows, scope and measured_ln_rms copy the data first and do
    # the rest outside the lock, to hold up the processing thread as little as possible.
    def live(self):
        """Everything the dashboard and wall display show, as one JSON-ready dict."""
        with self.lock:
            cfg = self._cfg
            pct = 100.0 * self.v_ln / cfg["nominal_v"] if self.v_ln is not None else None
            voltage = self.active.get("V")
            state = voltage["kind"] if voltage else ("NORMAL" if pct is not None else "NO DATA")
            # midnight passed with no new event yet: show today's counts as zero
            if self.counts and self._counts_day != datetime.now().date():
                self.counts, self._counts_day = {}, datetime.now().date()
            source = self.source.info()
            return {
                "v_ln": self.v_ln, "v_lg": self.v_lg, "v_ng": self.v_ng, "pct": pct,
                "frequency": self.frequency, "state": state,
                "spike_active": "SPIKE" in self.active, "ng_high": "NG" in self.active,
                "distortion": "D" in self.active, "thd": self.thd, "shape": self.shape,
                "active": [self._public(e) for e in self.active.values()],
                "counts": dict(self.counts),
                "recording": self.ring.end > 0 and self.error is None,
                "capturing": self.capture is not None,
                "rate": self.rate, "continuous_rate": self.rate / self._decim,
                "source": source, "error": self.error or source.get("error"),
                "uptime_s": time.time() - self.started,
            }

    def trend_rows(self, seconds):
        """Summary rows of the last `seconds`, counted back from the newest row."""
        with self.lock:
            rows = list(self.trend)
        if not rows:
            return []
        cutoff = rows[-1][0] - seconds
        return [r for r in rows if r[0] >= cutoff]

    def scope(self, cycles=3):
        """Last few cycles of L-N, L-G, N-G, starting at a rising zero crossing.

        Like an oscilloscope trigger: starting each view at a crossing keeps the
        dashboard waveform steady between refreshes. With no crossing (e.g. during
        an interruption) the view is just the newest samples.
        """
        with self.lock:
            cfg = self._cfg
            n_cycle = self.rate / cfg["nominal_hz"]
            need = int(n_cycle * cycles)
            # 2 extra cycles so there is room to find a crossing with `need` samples after it
            window = self.ring.get(self.ring.end - need - int(2 * n_cycle), self.ring.end).astype(np.float64)
            rate = self.rate
        if len(window) < need:
            return None
        ln = window[:, 0] - window[:, 1]
        crossings = rising_crossings(ln, 0.05 * cfg["nominal_v"] * SQRT2)
        # the latest crossing that still leaves `need` samples after it
        usable = crossings[crossings <= len(ln) - need]
        first = int(np.ceil(usable[-1])) if len(usable) else len(ln) - need
        part = window[first:first + need]
        return {"rate": rate,
                "ln": np.round(part[:, 0] - part[:, 1], 2).tolist(),
                "lg": np.round(part[:, 0], 2).tolist(), "ng": np.round(part[:, 1], 2).tolist()}

    def measured_ln_rms(self, seconds=2.0):
        """Average L-N RMS over the last `seconds` (for calibration).

        None if the ring holds less than 90 % of that time (e.g. just after start).
        """
        with self.lock:
            window = self.ring.get(self.ring.end - int(seconds * self.rate), self.ring.end).astype(np.float64)
        if len(window) < self.rate * seconds * 0.9:
            return None
        return float(np.sqrt(np.mean((window[:, 0] - window[:, 1]) ** 2)))

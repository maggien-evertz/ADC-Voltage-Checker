"""Signal processing thread.

For every block of samples from the source:
  1. convert codes to real volts:  L-G = CH0 * ratio_l,  N-G = CH1 * ratio_n,
     Line-Neutral = L-G - N-G  (correct on wall power and on a floating Asterion)
  2. frequency from rising zero crossings of L-N (interpolated between samples)
  3. RMS over one cycle, refreshed every half cycle (like IEC 61000-4-30 Urms(1/2))
  4. event detection with hysteresis: SAG / SWELL / INTERRUPTION on L-N RMS,
     SPIKE on instantaneous L-N, NG_HIGH on neutral-ground RMS
  5. full-rate clip around events (2 s before, 2 s after the last one ends)
  6. decimated continuous recording (~600 samples/s) + 50 ms summaries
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
from .config import (CONTINUOUS_TARGET_HZ, FREQ_MAX_HZ, FREQ_MIN_HZ, MAX_CLIP_SECONDS,
                     POST_EVENT_SECONDS, PRE_EVENT_SECONDS, SPIKE_HOLD_SECONDS, SQRT2,
                     SUMMARY_SECONDS, TREND_SECONDS, VOLTS_PER_CODE, WARMUP_SECONDS)

EVENT_KINDS = ("SAG", "SWELL", "INTERRUPTION", "SPIKE", "NG_HIGH")


# ==============================================================================
# helpers shared with the playback/export code
# ==============================================================================

def rising_crossings(signal, hysteresis):
    """Fractional sample positions where `signal` rises through 0.

    A crossing only counts after the signal has been below -hysteresis since the
    previous one, so noise around zero can't make extra crossings.
    """
    signal = np.asarray(signal, dtype=np.float64)
    below = signal < -hysteresis
    candidates = np.flatnonzero((signal[:-1] < 0) & (signal[1:] >= 0)) + 1
    result = []
    armed = False
    last = 0
    for c in candidates:
        if not armed and below[last:c].any():
            armed = True
        if armed:
            a, b = signal[c - 1], signal[c]
            result.append(c - 1 + (-a / (b - a) if b != a else 0.0))
            armed = False
            last = c
    return np.array(result)


def half_cycle_rms(signal, rate, nominal_hz):
    """(times_s, rms) of one-cycle windows stepped every half cycle."""
    n = max(4, int(round(rate / nominal_hz)))
    step = max(1, n // 2)
    signal = np.asarray(signal, dtype=np.float64)
    if len(signal) < n:
        return np.array([]), np.array([])
    csum = np.concatenate([[0.0], np.cumsum(signal * signal)])
    ends = np.arange(n, len(signal) + 1, step)
    rms = np.sqrt(np.maximum(csum[ends] - csum[ends - n], 0) / n)
    return ends / rate, rms


def cycle_frequencies(signal, rate, nominal_v):
    """(times_s, Hz) for each cycle between rising zero crossings."""
    crossings = rising_crossings(signal, 0.05 * nominal_v * SQRT2)
    if len(crossings) < 2:
        return np.array([]), np.array([])
    freq = rate / np.diff(crossings)
    keep = (freq > FREQ_MIN_HZ) & (freq < FREQ_MAX_HZ)
    return crossings[1:][keep] / rate, freq[keep]


class Ring:
    """Fixed-size circular buffer of float32 rows addressed by global sample index."""

    def __init__(self, capacity, columns):
        self.capacity = int(capacity)
        self.buf = np.zeros((self.capacity, columns), dtype=np.float32)
        self.end = 0                       # global index of the next sample

    def append(self, rows):
        n = len(rows)
        if n >= self.capacity:
            self.end += n
            self.buf[np.arange(self.end - self.capacity, self.end) % self.capacity] = rows[-self.capacity:]
            return
        pos = self.end % self.capacity
        first = min(n, self.capacity - pos)
        self.buf[pos:pos + first] = rows[:first]
        self.buf[:n - first] = rows[first:]
        self.end += n

    def get(self, start, stop):
        start = max(start, self.end - self.capacity, 0)
        stop = min(stop, self.end)
        if stop <= start:
            return self.buf[:0].copy()
        return self.buf[np.arange(start, stop) % self.capacity]


def new_id():
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


# ==============================================================================
# processing thread
# ==============================================================================

class Processor:
    def __init__(self, settings, storage, source):
        self.settings = settings
        self.storage = storage
        self.source = source
        self.lock = threading.Lock()
        self.nominal_rate = float(source.rate_hz)
        self.rate = self.nominal_rate
        self.ring = Ring(self.nominal_rate * (PRE_EVENT_SECONDS + 2.0), 2)   # L-G, N-G volts
        self.error = None
        self.started = time.time()
        self._thread = None
        self._stop = threading.Event()
        self._cfg = settings.snapshot()
        self._cfg_version = settings.version

        # timebase: sample index -> wall clock, and the measured sample rate
        self._anchor = None                         # (index, wall time)
        self._rate_points = collections.deque()     # (monotonic, index)
        # frequency
        self._crossing_last = None                  # global fractional index of last crossing
        self._armed = False
        self._prev_ln = 0.0
        self._periods = collections.deque(maxlen=10)
        self.frequency = None
        # RMS every half cycle
        self._next_rms = None
        self.v_ln = self.v_lg = self.v_ng = None
        # events
        self.active = {}                            # slot ('V', 'SPIKE', 'NG') -> event dict
        self._spike_last = 0
        self.recent = collections.deque(maxlen=50)  # finished + active events for the live pages
        self._counts_day = None
        self.counts = {}
        self.capture = None
        # summaries and recording
        self._next_summary = None
        self._bucket = []
        self.trend = collections.deque(maxlen=int(TREND_SECONDS / SUMMARY_SECONDS))
        self._chunk_summary = []
        self._decim = max(1, int(round(self.nominal_rate / CONTINUOUS_TARGET_HZ)))
        self._decim_rest = np.zeros((0, 2), dtype=np.float32)
        self._chunk_parts = []
        self._chunk_count = 0
        self._chunk_start = 0                      # global index of the chunk's first raw sample

    # ---------------------------------------------------------------- thread
    def start(self):
        self._load_today_counts()
        try:                                       # show the last 10 minutes again after a restart
            now = time.time()
            self.trend.extend(self.storage.summary_rows(now - TREND_SECONDS, now))
        except Exception:
            logging.exception("Could not reload the recent trend")
        self._thread = threading.Thread(target=self._run, name="processor", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        with self.lock:
            for slot in list(self.active):
                self._end_event(slot, self.ring.end)
            if self.capture:
                self._finalize_capture(self.ring.end)

    def _run(self):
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
        if self.settings.version != self._cfg_version:
            self._cfg = self.settings.snapshot()
            self._cfg_version = self.settings.version
        cfg = self._cfg
        lg = codes[:, 0] * (VOLTS_PER_CODE * cfg["ratio_l"])
        ng = codes[:, 1] * (VOLTS_PER_CODE * cfg["ratio_n"])
        rows = np.column_stack([lg, ng]).astype(np.float32)
        if missed:
            # keep the sample count honest: hold the last value over lost samples
            hold = np.repeat(self.ring.get(self.ring.end - 1, self.ring.end) if self.ring.end else rows[:1],
                             min(missed, int(self.rate)), axis=0)
            rows = np.concatenate([hold, rows])
        with self.lock:
            start = self.ring.end
            self.ring.append(rows)
            end = self.ring.end
            self._timebase(end, wall, mono)
            ln = rows[:, 0].astype(np.float64) - rows[:, 1]
            self._frequency(ln, start, cfg)
            self._rms_steps(end, cfg)
            self._spikes(ln, start, end, cfg)
            self._summaries(end)
            self._record(rows, end)
            self._feed_capture(end)

    def _timebase(self, end, wall, mono):
        if not self._rate_points or mono - self._rate_points[-1][0] >= 1.0:
            self._rate_points.append((mono, end))
            while mono - self._rate_points[0][0] > 120:
                self._rate_points.popleft()
            t0, i0 = self._rate_points[0]
            if mono - t0 >= 20 and self._anchor is not None:
                measured = (end - i0) / (mono - t0)
                if abs(measured / self.nominal_rate - 1) < 0.05:
                    # re-anchor first so timestamps stay continuous when the rate changes
                    self._anchor = (end, self.wall(end))
                    self.rate = measured
        if self._anchor is None or abs(self.wall(end) - wall) > 0.25:
            self._anchor = (end, wall)              # start, or the Pi clock was changed

    def wall(self, index):
        anchor_index, anchor_wall = self._anchor
        return anchor_wall + (index - anchor_index) / self.rate

    def _frequency(self, ln, start, cfg):
        hysteresis = 0.05 * cfg["nominal_v"] * SQRT2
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
                if FREQ_MIN_HZ < hz < FREQ_MAX_HZ:
                    self._periods.append(crossing - self._crossing_last)
            self._crossing_last = crossing
            self._armed = False
            last = c
        self._armed = self._armed or bool(below[last:].any())
        self._prev_ln = float(ln[-1])
        end = start + len(ln)
        if self._crossing_last is None or end - self._crossing_last > 0.5 * self.rate:
            self.frequency = None
            self._periods.clear()
        elif self._periods:
            self.frequency = self.rate * len(self._periods) / sum(self._periods)

    def _rms_steps(self, end, cfg):
        n = max(8, int(round(self.rate / cfg["nominal_hz"])))
        step = max(1, n // 2)
        if self._next_rms is None:
            self._next_rms = n
        warm = WARMUP_SECONDS * self.rate
        while self._next_rms <= end:
            p = self._next_rms
            window = self.ring.get(p - n, p).astype(np.float64)
            if len(window) == n:
                lg, ng = window[:, 0], window[:, 1]
                self.v_ln = float(np.sqrt(np.mean((lg - ng) ** 2)))
                self.v_lg = float(np.sqrt(np.mean(lg ** 2)))
                self.v_ng = float(np.sqrt(np.mean(ng ** 2)))
                self._bucket.append(self.v_ln)
                if p > warm:
                    self._detect_voltage(p, cfg)
                    self._detect_neutral(p, cfg)
            self._next_rms += step

    # ---------------------------------------------------------------- events
    def _detect_voltage(self, index, cfg):
        pct = 100.0 * self.v_ln / cfg["nominal_v"]
        event = self.active.get("V")
        if event is None:
            kind = ("INTERRUPTION" if pct < cfg["interruption_pct"] else
                    "SAG" if pct < cfg["sag_pct"] else
                    "SWELL" if pct > cfg["swell_pct"] else None)
            if kind:
                self._start_event("V", kind, index, pct, self.v_ln, cfg)
            return
        event["min_pct"] = min(event["min_pct"], pct)
        event["max_pct"] = max(event["max_pct"], pct)
        if event["kind"] == "SAG" and pct < cfg["interruption_pct"]:
            event["kind"] = "INTERRUPTION"
        hysteresis = cfg["hysteresis_pct"]
        if event["kind"] in ("SAG", "INTERRUPTION"):
            event["worst_v"] = min(event["worst_v"], self.v_ln)
            done = pct >= cfg["sag_pct"] + hysteresis
        else:
            event["worst_v"] = max(event["worst_v"], self.v_ln)
            done = pct <= cfg["swell_pct"] - hysteresis
        if done:
            self._end_event("V", index)

    def _detect_neutral(self, index, cfg):
        event = self.active.get("NG")
        if event is None:
            if self.v_ng > cfg["ng_warn_v"]:
                self._start_event("NG", "NG_HIGH", index, None, self.v_ng, cfg)
            return
        event["worst_v"] = max(event["worst_v"], self.v_ng)
        if self.v_ng < 0.8 * cfg["ng_warn_v"]:
            self._end_event("NG", index)

    def _spikes(self, ln, start, end, cfg):
        if end <= WARMUP_SECONDS * self.rate:
            return
        limit = cfg["spike_pct"] / 100.0 * cfg["nominal_v"] * SQRT2
        over = np.flatnonzero(np.abs(ln) > limit)
        if len(over):
            peak = float(np.max(np.abs(ln[over])))
            pct = 100.0 * peak / (cfg["nominal_v"] * SQRT2)
            event = self.active.get("SPIKE")
            if event is None:
                event = self._start_event("SPIKE", "SPIKE", start + int(over[0]), pct, peak, cfg)
            event["max_pct"] = max(event["max_pct"], pct)
            event["worst_v"] = max(event["worst_v"], peak)
            self._spike_last = start + int(over[-1])
        elif "SPIKE" in self.active and end - self._spike_last > SPIKE_HOLD_SECONDS * self.rate:
            self._end_event("SPIKE", self._spike_last + 1)

    def _start_event(self, slot, kind, index, pct, volts, cfg):
        capture = self._ensure_capture(index)
        event = {
            "id": new_id(), "kind": kind, "start": self.wall(index), "end": None, "duration_s": None,
            "min_pct": pct, "max_pct": pct, "worst_v": volts, "nominal_v": cfg["nominal_v"],
            "clip_id": capture["id"], "clip_offset_s": (index - capture["start"]) / self.rate,
            "_index": index,
        }
        self.active[slot] = event
        self.recent.appendleft(event)
        self._count(kind)
        self.storage.put("event_start", self._public(event))
        return event

    def _end_event(self, slot, index):
        event = self.active.pop(slot)
        event["end"] = self.wall(index)
        event["duration_s"] = (index - event["_index"]) / self.rate
        record = self._public(event)
        self.storage.put("event_end", record)
        logs.log_event({"event": f"{event['kind']} detected", **record})
        if self.capture:
            self.capture["post_until"] = max(self.capture["post_until"] or 0,
                                             index + int(POST_EVENT_SECONDS * self.rate))

    @staticmethod
    def _public(event):
        return {k: v for k, v in event.items() if not k.startswith("_")}

    def _count(self, kind):
        today = datetime.now().date()
        if today != self._counts_day:
            self._counts_day, self.counts = today, {}
        self.counts[kind] = self.counts.get(kind, 0) + 1

    def active_event_ids(self):
        with self.lock:
            return [e["id"] for e in self.active.values()]

    def forget_deleted_events(self):
        """After events were deleted from storage: drop them from the live lists and
        recount today's events (events still in progress stay)."""
        with self.lock:
            active = {e["id"] for e in self.active.values()}
            self.recent = collections.deque((e for e in self.recent if e["id"] in active), maxlen=50)
        self._load_today_counts()

    def _load_today_counts(self):
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        try:
            self.counts = self.storage.count_events_since(midnight)
        except Exception:
            logging.exception("Could not read today's event counts")
        self._counts_day = datetime.now().date()

    # ---------------------------------------------------------------- clips
    def _ensure_capture(self, index):
        if self.capture is None:
            first = max(index - int(PRE_EVENT_SECONDS * self.rate), self.ring.end - self.ring.capacity, 0)
            self.capture = {"id": new_id(), "start": first, "written": first, "parts": [],
                            "post_until": None, "truncated": False}
        return self.capture

    def _feed_capture(self, end):
        capture = self.capture
        if capture is None:
            return
        if capture["written"] < end:
            capture["parts"].append(self.ring.get(capture["written"], end))
            capture["written"] = end
        if end - capture["start"] >= MAX_CLIP_SECONDS * self.rate:
            capture["truncated"] = bool(self.active)
            self._finalize_capture(end)
        elif not self.active and capture["post_until"] is not None and end >= capture["post_until"]:
            self._finalize_capture(capture["post_until"])

    def _finalize_capture(self, stop):
        capture, self.capture = self.capture, None
        if not capture["parts"]:
            return
        data = np.concatenate(capture["parts"])[: max(1, stop - capture["start"])]
        self.storage.put("clip", {
            "id": capture["id"], "t0": self.wall(capture["start"]), "rate": self.rate,
            "lg": data[:, 0], "ng": data[:, 1], "truncated": capture["truncated"],
        })

    # ---------------------------------------------------------------- recording
    def _summaries(self, end):
        step = int(round(SUMMARY_SECONDS * self.rate))
        if self._next_summary is None:
            self._next_summary = end + step
        while self._next_summary <= end:
            values = self._bucket or ([self.v_ln] if self.v_ln is not None else [])
            self._bucket = []
            if values:
                row = (self.wall(self._next_summary), min(values), max(values),
                       self.frequency if self.frequency is not None else float("nan"),
                       self.v_ng if self.v_ng is not None else float("nan"))
                self.trend.append(row)
                self._chunk_summary.append(row)
            self._next_summary += step

    def _record(self, rows, end):
        """Average blocks of `decim` samples and store 1-second chunks."""
        data = np.concatenate([self._decim_rest, rows])
        usable = len(data) - len(data) % self._decim
        self._decim_rest = data[usable:]
        if not usable:
            return
        decimated = data[:usable].reshape(-1, self._decim, 2).mean(axis=1)
        self._chunk_parts.append(decimated)
        self._chunk_count += len(decimated)
        rate = self.rate / self._decim
        per_chunk = max(1, int(round(rate)))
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
    def live(self):
        with self.lock:
            cfg = self._cfg
            pct = 100.0 * self.v_ln / cfg["nominal_v"] if self.v_ln is not None else None
            voltage = self.active.get("V")
            state = voltage["kind"] if voltage else ("NORMAL" if pct is not None else "NO DATA")
            if self.counts and self._counts_day != datetime.now().date():
                self.counts, self._counts_day = {}, datetime.now().date()
            source = self.source.info()
            return {
                "v_ln": self.v_ln, "v_lg": self.v_lg, "v_ng": self.v_ng, "pct": pct,
                "frequency": self.frequency, "state": state,
                "spike_active": "SPIKE" in self.active, "ng_high": "NG" in self.active,
                "active": [self._public(e) for e in self.active.values()],
                "recent": [self._public(e) for e in list(self.recent)[:12]],
                "counts": dict(self.counts),
                "recording": self.ring.end > 0 and self.error is None,
                "capturing": self.capture is not None,
                "rate": self.rate, "continuous_rate": self.rate / self._decim,
                "source": source, "error": self.error or source.get("error"),
                "uptime_s": time.time() - self.started,
            }

    def trend_rows(self, seconds):
        with self.lock:
            rows = list(self.trend)
        if not rows:
            return []
        cutoff = rows[-1][0] - seconds
        return [r for r in rows if r[0] >= cutoff]

    def scope(self, cycles=3):
        """Last few cycles of L-N, L-G, N-G, starting at a rising zero crossing."""
        with self.lock:
            cfg = self._cfg
            n_cycle = self.rate / cfg["nominal_hz"]
            need = int(n_cycle * cycles)
            window = self.ring.get(self.ring.end - need - int(2 * n_cycle), self.ring.end).astype(np.float64)
            rate = self.rate
        if len(window) < need:
            return None
        ln = window[:, 0] - window[:, 1]
        crossings = rising_crossings(ln, 0.05 * cfg["nominal_v"] * SQRT2)
        usable = crossings[crossings <= len(ln) - need]
        first = int(np.ceil(usable[-1])) if len(usable) else len(ln) - need
        part = window[first:first + need]
        triggered = bool(len(usable))
        return {"rate": rate, "triggered": triggered,
                "ln": np.round(part[:, 0] - part[:, 1], 2).tolist(),
                "lg": np.round(part[:, 0], 2).tolist(), "ng": np.round(part[:, 1], 2).tolist()}

    def measured_ln_rms(self, seconds=2.0):
        """Average L-N RMS over the last `seconds` (for calibration)."""
        with self.lock:
            window = self.ring.get(self.ring.end - int(seconds * self.rate), self.ring.end).astype(np.float64)
        if len(window) < self.rate * seconds * 0.9:
            return None
        return float(np.sqrt(np.mean((window[:, 0] - window[:, 1]) ** 2)))

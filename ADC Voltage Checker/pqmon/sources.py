"""Sample sources. Each one runs in its own thread and puts blocks on a queue:

    (codes, missed, wall_time, monotonic_time)
    codes   int32 array, shape (n, 3): raw ADC codes for CH0, CH1, CH2
    missed  samples estimated lost just before this block (0 normally)

CReaderSource       native/adc_reader.c, ~8000 samples/s (built automatically)
PythonReaderSource  fallback if gcc is missing, ~1000 samples/s
SimulatedSource     fake mains with occasional sags/swells/spikes (--simulate)

The consumer is Processor in dsp.py. Codes are raw: dsp converts them to volts
with VOLTS_PER_CODE and the divider ratios. The queue decouples the two
threads so short processing delays don't stall reading; if the queue fills
up, blocks are dropped and counted as missed (see SourceBase._put).
"""

import logging
import math
import os
import queue
import shutil
import subprocess
import threading
import time

import numpy as np

from .config import NATIVE_DIR, SPI_HZ_FAST, SPI_PATH, VOLTS_PER_CODE
from .hardware import STATUS_READY_CH0_CH1, STATUS_SEC_FAIL, status_valid

# One record as written by the C reader to its stdout. Must match record_t in
# native/adc_reader.c byte for byte ("<" = little-endian, i4 = int32, u2 = uint16).
RECORD = np.dtype([("ch", "<i4", 3), ("status", "<u2"), ("missed", "<u2")])   # 16 bytes
C_SOURCE = NATIVE_DIR / "adc_reader.c"
C_BINARY = NATIVE_DIR / "build" / "adc_reader"


# ==============================================================================
# common base: thread, queue and counters
# ==============================================================================

class SourceBase:
    """Shared plumbing for every source. Subclasses only write _run().

    _run() loops until self._stop is set, calling _put() with each block.
    `samples`, `missed` and `error` reach the web pages through info();
    they are written by the source's own threads and only read elsewhere.
    """
    name = "source"

    def __init__(self, rate_hz):
        self.rate_hz = rate_hz
        # Up to 4000 blocks waiting. Each source sends a block every ~10-20 ms,
        # so this is roughly half a minute or more of slack before anything is dropped.
        self.queue = queue.Queue(maxsize=4000)
        self.error = None
        self.samples = 0
        self.missed = 0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        """Start _run() in a daemon thread (it won't keep the process alive on exit)."""
        self._thread = threading.Thread(target=self._run_guarded, name=self.name, daemon=True)
        self._thread.start()

    def stop(self):
        """Ask the thread to stop. Doesn't wait for it."""
        self._stop.set()

    def alive(self):
        """True while the reading thread is running. dsp uses this to report a dead source."""
        return self._thread is not None and self._thread.is_alive()

    def info(self):
        """Status dict for the web pages."""
        return {"name": self.name, "rate_hz": self.rate_hz, "samples": self.samples,
                "missed": self.missed, "error": self.error}

    def _put(self, codes, missed):
        """Queue one block, stamped with the wall-clock and monotonic time now.

        Waits up to 1 s for room; if the queue is still full the block is
        thrown away and its samples are added to `missed`.
        """
        self.samples += len(codes)
        self.missed += missed
        try:
            self.queue.put((codes, missed, time.time(), time.monotonic()), timeout=1.0)
        except queue.Full:
            self.missed += len(codes)         # processing fell behind; drop the block

    def _run_guarded(self):
        """Run _run(); if it raises, keep the message in `error` and log it.

        The thread then ends, alive() turns False and dsp shows the error.
        """
        try:
            self._run()
        except Exception as exc:
            self.error = str(exc)
            logging.exception("Sample source %s stopped", self.name)


# ==============================================================================
# fast C reader
# ==============================================================================

# Python is too slow to poll the ADC 8000 times a second, so a small C program
# does the SPI reading and streams binary records to us through a pipe
# (its stdout). This section builds that program and turns its output into
# queue blocks.

def build_c_reader():
    """Compile native/adc_reader.c if the binary is missing or older than the source.

    Returns the binary's path. Raises RuntimeError if there is no compiler or
    the build fails (the caller then falls back to the Python reader).
    """
    # Editing adc_reader.c makes it newer than the binary, so it rebuilds on next start.
    if C_BINARY.exists() and C_BINARY.stat().st_mtime >= C_SOURCE.stat().st_mtime:
        return C_BINARY
    compiler = shutil.which("gcc") or shutil.which("cc")
    if not compiler:
        raise RuntimeError("gcc not found. Install it with: sudo apt install gcc")
    C_BINARY.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run([compiler, "-O2", "-Wall", "-o", str(C_BINARY), str(C_SOURCE)],
                            capture_output=True, text=True, timeout=120)
    if result.returncode:
        # Last 500 characters of the compiler output, enough to show the error in the log.
        raise RuntimeError("Building the C reader failed: " + (result.stderr or result.stdout)[-500:])
    logging.info("Built C reader %s", C_BINARY)
    return C_BINARY


class CReaderSource(SourceBase):
    """Runs native/adc_reader.c as a child process and reads its stdout.

    The ADC must already be configured (AdcHardware.configure) and the
    Python SPI handle released, because the C program opens the SPI device itself.
    """
    name = "C reader"

    def __init__(self, binary, rate_hz, spi_hz=SPI_HZ_FAST):
        super().__init__(rate_hz)
        self._binary = binary
        self._spi_hz = spi_hz
        self._process = None

    def info(self):
        """Base status plus the SPI clock the C reader runs at."""
        return {**super().info(), "spi_hz": self._spi_hz}

    def _run(self):
        """Start the C program and turn its byte stream into queue blocks.

        A pipe delivers bytes, not whole records, so a read can end in the
        middle of a record. `pending` keeps the leftover bytes until the rest
        arrives. The loop ends when the program exits (read returns no bytes).
        """
        # Arguments: SPI device, SPI clock, expected sample rate (used by the
        # C program to time its polling and estimate missed samples).
        # bufsize=0: no Python-side buffering, so data arrives as soon as it's written.
        self._process = subprocess.Popen(
            [str(self._binary), SPI_PATH, str(self._spi_hz), f"{self.rate_hz:.3f}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        # stderr is read in its own thread: otherwise its pipe could fill up and
        # block the C program, and errors would only be seen after it exits.
        threading.Thread(target=self._read_stderr, daemon=True).start()
        fd = self._process.stdout.fileno()
        pending = b""
        while not self._stop.is_set():
            # os.read returns whatever is available (up to 256 records' worth)
            # instead of waiting for the full amount.
            chunk = os.read(fd, RECORD.itemsize * 256)
            if not chunk:
                break
            pending += chunk
            whole = len(pending) - len(pending) % RECORD.itemsize      # bytes in complete records
            if not whole:
                continue
            records = np.frombuffer(pending[:whole], dtype=RECORD)
            pending = pending[whole:]
            # The whole block's missed count is reported together; dsp pads the
            # gap in front of the block (it can't tell where in the block it was).
            missed = int(records["missed"].sum())
            self._put(records["ch"].astype(np.int32), missed)
        # If we were asked to stop, an exit is expected. Otherwise the C program
        # died on its own: raise so the error is recorded and shown.
        code = self._process.wait(timeout=5) if self._stop.is_set() else self._process.poll()
        if not self._stop.is_set():
            self.error = self.error or f"C reader exited (code {code})."
            raise RuntimeError(self.error)

    def _read_stderr(self):
        """Log each line the C program prints to stderr and keep the last one as `error`."""
        for line in self._process.stderr:
            message = line.decode("utf-8", errors="replace").strip()
            if message:
                self.error = message
                logging.error("C reader: %s", message)

    def stop(self):
        """Stop the C program: SIGTERM first (it flushes and exits cleanly), SIGKILL after 3 s.

        Its exit closes the pipe, which wakes the os.read() in _run so the thread ends.
        """
        super().stop()
        if self._process and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._process.kill()


# ==============================================================================
# Python fallback reader
# ==============================================================================

class PythonReaderSource(SourceBase):
    """Polls the ADC from Python using AdcHardware.read_frame().

    Slower than the C reader, so the ADC is set to ~1000 samples/s for it.
    Unlike the C reader it does not estimate missed samples (always reports 0).
    """
    name = "Python reader"

    def __init__(self, hardware, rate_hz):
        super().__init__(rate_hz)
        self._hw = hardware

    def _run(self):
        """Poll frames; keep the ones with new CH0+CH1 data and send them in small blocks."""
        block = []
        last_flush = time.monotonic()
        while not self._stop.is_set():
            status, ch0, ch1, ch2 = self._hw.read_frame()
            # Unlike the C reader, one bad STATUS stops this source at once.
            if not status_valid(status):
                raise RuntimeError(f"Unexpected ADC STATUS 0x{status:04X}; check SPI wiring.")
            if status & STATUS_SEC_FAIL:
                raise RuntimeError(f"ADC reported SEC_FAIL (STATUS 0x{status:04X}).")
            if (status & STATUS_READY_CH0_CH1) != STATUS_READY_CH0_CH1:
                time.sleep(0.0002)             # no new sample yet; 0.2 ms is well under a 1 ms sample period
                continue
            block.append((ch0, ch1, ch2))
            now = time.monotonic()
            # Send every 32 samples or 20 ms, whichever comes first, so the
            # dashboard stays live without queueing one tiny block per sample.
            if len(block) >= 32 or now - last_flush > 0.02:
                self._put(np.array(block, dtype=np.int32), 0)
                block = []
                last_flush = now


# ==============================================================================
# simulator (no hardware needed)
# ==============================================================================

class SimulatedSource(SourceBase):
    """120 V / 60 Hz mains on CH0 (Line-ground) with 3rd/5th harmonics and a
    ~1.5 V neutral on CH1, plus a random disturbance every ~40 s (sag, swell,
    interruption, spike, brownout or distortion)."""
    name = "Simulator"

    def __init__(self, rate_hz=8000, ratio=500.0, nominal_v=120.0, nominal_hz=60.0):
        super().__init__(rate_hz)
        self._ratio = ratio
        self._v = nominal_v
        self._hz = nominal_hz

    def _run(self):
        """Generate 10 ms blocks of fake samples, paced to real time.

        Builds volts first, then converts them back to raw ADC codes so dsp
        handles them exactly like real data. The ratio passed in at start
        (ratio_l) is used for both channels, so the simulated N-G only reads
        1.5 V if ratio_n equals ratio_l.
        """
        rng = np.random.default_rng()
        block_n = int(self.rate_hz / 100)   # samples per 10 ms block
        index = 0                           # total samples generated so far (the simulated clock)
        phase = 0.0
        start = time.monotonic()
        next_event = 15.0                   # first disturbance 15 s after start
        event = None                        # (kind, start_s, length_s, value)
        code_per_volt = 1.0 / (VOLTS_PER_CODE * self._ratio)
        while not self._stop.is_set():
            t = (index + np.arange(block_n)) / self.rate_hz
            now_s = index / self.rate_hz
            # ---- pick a new disturbance when it's time. "sag" is listed twice, so
            # it is twice as likely. Lengths (s) and values: sag to 70% for 0.4 s,
            # swell to 115% for 0.6 s, interruption to 2% for 0.15 s, 2 ms spike,
            # brownout to 93% for 70 s (BROWNOUT after brownout_s, default 60 s),
            # distortion = wave clipped flat at 80% of its peak for 2 s.
            if event is None and now_s >= next_event:
                kind = rng.choice(["sag", "swell", "interruption", "spike", "sag", "brownout", "distortion"])
                event = (kind, now_s,
                         {"sag": 0.4, "swell": 0.6, "interruption": 0.15, "spike": 0.002,
                          "brownout": 70.0, "distortion": 2.0}[kind],
                         {"sag": 0.70, "swell": 1.15, "interruption": 0.02, "spike": 0,
                          "brownout": 0.93, "distortion": 0.8}[kind])
                next_event = now_s + rng.uniform(25, 55)
            # ---- apply it to the samples of this block that fall inside it:
            # sags/swells/interruptions/brownouts scale the wave, a spike adds +260 V
            # on top, distortion clips the wave's peaks.
            gain = np.ones(block_n)
            spike = np.zeros(block_n)
            clip = np.full(block_n, np.inf)
            if event is not None:
                kind, ev_start, length, value = event
                inside = (t >= ev_start) & (t < ev_start + length)
                if kind == "spike":
                    spike[inside] = 260.0
                elif kind == "distortion":
                    clip[inside] = value
                else:
                    gain[inside] = value
                if now_s > ev_start + length + 0.1:
                    event = None
            # ---- the wave itself. Frequency drifts +/-0.02 Hz slowly so the
            # frequency display moves. `phase` carries over between blocks so
            # the sine has no jump at block edges.
            freq = self._hz + 0.02 * math.sin(now_s / 20)
            phases = phase + 2 * np.pi * freq * np.arange(block_n) / self.rate_hz
            phase = (phase + 2 * np.pi * freq * block_n / self.rate_hz) % (2 * np.pi)
            peak = self._v * math.sqrt(2)
            # Line-ground: fundamental + 3% 3rd + 2% 5th harmonic + a little noise.
            wave = np.sin(phases) + 0.03 * np.sin(3 * phases) + 0.02 * np.sin(5 * phases)
            line = gain * peak * np.clip(wave, -clip, clip)
            line += spike + rng.normal(0, 0.15, block_n)
            # Neutral-ground: 1.5 V RMS, slightly phase-shifted, plus noise.
            neutral = 1.5 * math.sqrt(2) * np.sin(phases + 0.3) + rng.normal(0, 0.05, block_n)
            # Volts -> raw codes (CH2 unused, all zeros).
            codes = np.column_stack([line * code_per_volt, neutral * code_per_volt, np.zeros(block_n)])
            self._put(np.round(codes).astype(np.int32), 0)
            index += block_n
            # Sleep until real time catches up with the simulated time. Pacing
            # against `start` (not per block) keeps small sleep errors from adding up.
            delay = start + index / self.rate_hz - time.monotonic()
            if delay > 0:
                time.sleep(delay)

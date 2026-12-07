"""Sample sources. Each one runs in its own thread and puts blocks on a queue:

    (codes, missed, wall_time, monotonic_time)
    codes   int32 array, shape (n, 3): raw ADC codes for CH0, CH1, CH2
    missed  samples estimated lost just before this block (0 normally)

CReaderSource       native/adc_reader.c, ~8000 samples/s (built automatically)
PythonReaderSource  fallback if gcc is missing, ~1000 samples/s
SimulatedSource     fake mains with occasional sags/swells/spikes (--simulate)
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

RECORD = np.dtype([("ch", "<i4", 3), ("status", "<u2"), ("missed", "<u2")])   # 16 bytes
C_SOURCE = NATIVE_DIR / "adc_reader.c"
C_BINARY = NATIVE_DIR / "build" / "adc_reader"


class SourceBase:
    name = "source"

    def __init__(self, rate_hz):
        self.rate_hz = rate_hz
        self.queue = queue.Queue(maxsize=4000)
        self.error = None
        self.samples = 0
        self.missed = 0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run_guarded, name=self.name, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def alive(self):
        return self._thread is not None and self._thread.is_alive()

    def info(self):
        return {"name": self.name, "rate_hz": self.rate_hz, "samples": self.samples,
                "missed": self.missed, "error": self.error}

    def _put(self, codes, missed):
        self.samples += len(codes)
        self.missed += missed
        try:
            self.queue.put((codes, missed, time.time(), time.monotonic()), timeout=1.0)
        except queue.Full:
            self.missed += len(codes)         # processing fell behind; drop the block

    def _run_guarded(self):
        try:
            self._run()
        except Exception as exc:
            self.error = str(exc)
            logging.exception("Sample source %s stopped", self.name)


# ==============================================================================
# fast C reader
# ==============================================================================

def build_c_reader():
    """Compile native/adc_reader.c if the binary is missing or older than the source."""
    if C_BINARY.exists() and C_BINARY.stat().st_mtime >= C_SOURCE.stat().st_mtime:
        return C_BINARY
    compiler = shutil.which("gcc") or shutil.which("cc")
    if not compiler:
        raise RuntimeError("gcc not found. Install it with: sudo apt install gcc")
    C_BINARY.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run([compiler, "-O2", "-Wall", "-o", str(C_BINARY), str(C_SOURCE)],
                            capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise RuntimeError("Building the C reader failed: " + (result.stderr or result.stdout)[-500:])
    logging.info("Built C reader %s", C_BINARY)
    return C_BINARY


class CReaderSource(SourceBase):
    name = "C reader"

    def __init__(self, binary, rate_hz, spi_hz=SPI_HZ_FAST):
        super().__init__(rate_hz)
        self._binary = binary
        self._spi_hz = spi_hz
        self._process = None

    def info(self):
        return {**super().info(), "spi_hz": self._spi_hz}

    def _run(self):
        self._process = subprocess.Popen(
            [str(self._binary), SPI_PATH, str(self._spi_hz), f"{self.rate_hz:.3f}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        threading.Thread(target=self._read_stderr, daemon=True).start()
        fd = self._process.stdout.fileno()
        pending = b""
        while not self._stop.is_set():
            chunk = os.read(fd, RECORD.itemsize * 256)
            if not chunk:
                break
            pending += chunk
            whole = len(pending) - len(pending) % RECORD.itemsize
            if not whole:
                continue
            records = np.frombuffer(pending[:whole], dtype=RECORD)
            pending = pending[whole:]
            missed = int(records["missed"].sum())
            self._put(records["ch"].astype(np.int32), missed)
        code = self._process.wait(timeout=5) if self._stop.is_set() else self._process.poll()
        if not self._stop.is_set():
            self.error = self.error or f"C reader exited (code {code})."
            raise RuntimeError(self.error)

    def _read_stderr(self):
        for line in self._process.stderr:
            message = line.decode("utf-8", errors="replace").strip()
            if message:
                self.error = message
                logging.error("C reader: %s", message)

    def stop(self):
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
    name = "Python reader"

    def __init__(self, hardware, rate_hz):
        super().__init__(rate_hz)
        self._hw = hardware

    def _run(self):
        block = []
        last_flush = time.monotonic()
        while not self._stop.is_set():
            status, ch0, ch1, ch2 = self._hw.read_frame()
            if not status_valid(status):
                raise RuntimeError(f"Unexpected ADC STATUS 0x{status:04X}; check SPI wiring.")
            if status & STATUS_SEC_FAIL:
                raise RuntimeError(f"ADC reported SEC_FAIL (STATUS 0x{status:04X}).")
            if (status & STATUS_READY_CH0_CH1) != STATUS_READY_CH0_CH1:
                time.sleep(0.0002)
                continue
            block.append((ch0, ch1, ch2))
            now = time.monotonic()
            if len(block) >= 32 or now - last_flush > 0.02:
                self._put(np.array(block, dtype=np.int32), 0)
                block = []
                last_flush = now


# ==============================================================================
# simulator (no hardware needed)
# ==============================================================================

class SimulatedSource(SourceBase):
    """120 V / 60 Hz mains on CH0 (Line-ground) with 3rd/5th harmonics and a
    ~1.5 V neutral on CH1, plus a random disturbance every ~40 s."""
    name = "Simulator"

    def __init__(self, rate_hz=8000, ratio=500.0, nominal_v=120.0, nominal_hz=60.0):
        super().__init__(rate_hz)
        self._ratio = ratio
        self._v = nominal_v
        self._hz = nominal_hz

    def _run(self):
        rng = np.random.default_rng()
        block_n = int(self.rate_hz / 100)
        index = 0
        phase = 0.0
        start = time.monotonic()
        next_event = 15.0
        event = None                        # (kind, start_s, length_s, value)
        code_per_volt = 1.0 / (VOLTS_PER_CODE * self._ratio)
        while not self._stop.is_set():
            t = (index + np.arange(block_n)) / self.rate_hz
            now_s = index / self.rate_hz
            if event is None and now_s >= next_event:
                kind = rng.choice(["sag", "swell", "interruption", "spike", "sag"])
                event = (kind, now_s, {"sag": 0.4, "swell": 0.6, "interruption": 0.15, "spike": 0.002}[kind],
                         {"sag": 0.70, "swell": 1.15, "interruption": 0.02, "spike": 0}[kind])
                next_event = now_s + rng.uniform(25, 55)
            gain = np.ones(block_n)
            spike = np.zeros(block_n)
            if event is not None:
                kind, ev_start, length, value = event
                inside = (t >= ev_start) & (t < ev_start + length)
                if kind == "spike":
                    spike[inside] = 260.0
                else:
                    gain[inside] = value
                if now_s > ev_start + length + 0.1:
                    event = None
            freq = self._hz + 0.02 * math.sin(now_s / 20)
            phases = phase + 2 * np.pi * freq * np.arange(block_n) / self.rate_hz
            phase = (phase + 2 * np.pi * freq * block_n / self.rate_hz) % (2 * np.pi)
            peak = self._v * math.sqrt(2)
            line = gain * peak * (np.sin(phases) + 0.03 * np.sin(3 * phases) + 0.02 * np.sin(5 * phases))
            line += spike + rng.normal(0, 0.15, block_n)
            neutral = 1.5 * math.sqrt(2) * np.sin(phases + 0.3) + rng.normal(0, 0.05, block_n)
            codes = np.column_stack([line * code_per_volt, neutral * code_per_volt, np.zeros(block_n)])
            self._put(np.round(codes).astype(np.int32), 0)
            index += block_n
            delay = start + index / self.rate_hz - time.monotonic()
            if delay > 0:
                time.sleep(delay)

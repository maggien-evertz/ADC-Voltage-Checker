#!/usr/bin/env python3
"""AC power quality monitor - ISO ADC 7 (AMC131M03) on a Raspberry Pi.

command to run script in ssh terminal:
    /home/pi/adc-plot-env/bin/python /home/pi/Scripts/pq_monitor.py
then open  http://<pi-ip>:5000  in a browser.

Options:
    --simulate        fake mains signal, no hardware (for trying the pages on a PC)
    --python-reader   skip the fast C reader (~1000 samples/s instead of ~8000)
    --port N          web server port (default 5000)

The code is split into modules in pqmon/ - see pqmon/__init__.py for a map.
"""

# ==============================================================================
# imports
# ==============================================================================
# This file only wires the program together. The real work happens in pqmon/:
#   source (sources.py)  -> reads raw ADC codes in its own thread, puts blocks on a queue
#   Processor (dsp.py)   -> takes blocks off that queue, computes volts/RMS/events
#   Storage (storage.py) -> writes recordings, clips and events to SQLite
#   web (web.py)         -> Flask server the browser pages talk to
# Each of these runs in its own background thread; the main thread just waits.

import argparse
import logging
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # find pqmon/ from any working directory

from pqmon import logs  # noqa: E402
from pqmon.clock import ClockManager
from pqmon.config import FALLBACK_RATE_HZ, SPI_HZ_FAST, TARGET_RATE_HZ, Settings
from pqmon.dsp import Processor
from pqmon.storage import Storage
from pqmon.web import create_app


# ==============================================================================
# sample source selection
# ==============================================================================

def open_source(args, settings):
    """Return (source, hardware or None).

    Picks where samples come from, in order of preference:
      --simulate         -> SimulatedSource (no hardware, hw is None)
      C reader builds    -> CReaderSource at ~8000 samples/s
      otherwise          -> PythonReaderSource at ~1000 samples/s
    For the two hardware sources the ADC is reset, its sample rate is measured
    and the oversampling ratio (OSR) is set so the rate is close to the target.
    The returned hardware object still owns the GPIO pins and must be closed on exit.
    """
    from pqmon import sources
    if args.simulate:
        cfg = settings.snapshot()
        return sources.SimulatedSource(TARGET_RATE_HZ, cfg["ratio_l"], cfg["nominal_v"], cfg["nominal_hz"]), None

    # Hardware path. AdcHardware is imported only here because it needs spidev
    # and gpiozero, which exist on the Pi but not on a PC running --simulate.
    from pqmon.hardware import AdcHardware
    hw = AdcHardware()
    try:
        # Try to compile/find the C reader. Any failure (no gcc, compile error)
        # is logged and we fall back to the slower Python reader.
        binary = None
        if not args.python_reader:
            try:
                binary = sources.build_c_reader()
            except Exception as exc:
                logging.error("Fast C reader unavailable, using the Python reader: %s", exc)
        # The Python reader can't keep up with 8000 samples/s, so ask for less.
        target = TARGET_RATE_HZ if binary else FALLBACK_RATE_HZ
        # Measure the ADC's real rate at a known OSR, then pick the OSR closest
        # to the target. `rate` is the expected rate after the change.
        code, rate, probe = hw.probe_and_choose_osr(target)
        logging.info("ADC probe: %.0f samples/s at OSR 4096 -> OSR code %d, ~%.0f samples/s", probe, code, rate)
        hw.configure(code)                       # reset again and apply the chosen OSR
        if binary:
            hw.release_spi()                     # the C reader opens the SPI device itself
            return sources.CReaderSource(binary, rate), hw
        hw.spi.max_speed_hz = SPI_HZ_FAST        # Python needs short frames to keep up
        return sources.PythonReaderSource(hw, rate), hw
    except Exception:
        hw.close()                               # free the GPIO pins/SPI before reporting the error
        raise


# ==============================================================================
# start-up and shutdown
# ==============================================================================

def main():
    """Start every part of the program, wait for Ctrl+C / SIGTERM, then shut down.

    Returns the process exit code: 0 for a normal stop, 1 if start-up failed.
    """
    # ------------------------------------------------------------ command line
    parser = argparse.ArgumentParser(description="AC power quality monitor")
    parser.add_argument("--simulate", action="store_true")
    parser.add_argument("--python-reader", action="store_true")
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()

    # tzset() exists on Linux only (hasattr check skips it on Windows).
    if hasattr(time, "tzset"):                   # keep Python's local time = the Pi's timezone
        os.environ.pop("TZ", None)
        time.tzset()

    # ------------------------------------------------------- settings, logging
    settings = Settings()
    logs.setup_logging(settings.snapshot()["retention_days"])

    # stop_event is the one "please shut down" flag shared by every thread.
    # The signal handlers only set it; the actual shutdown runs in `finally`.
    stop_event = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())   # systemctl stop / kill

    # ------------------------------------------------------------ the threads
    # Start order: storage first (the processor writes to it), then the sample
    # source, then the processor that reads the source's queue, then the web
    # server that reads from all of them.
    storage = Storage(settings)
    storage.start()
    clock = ClockManager(stop_event)
    hw = None
    source = processor = None
    try:
        source, hw = open_source(args, settings)
        source.start()
        processor = Processor(settings, storage, source)
        processor.start()
        if not args.simulate:
            clock.start()                        # internet/NTP checks for the Pi's clock; not run with the simulator
        app = create_app({"settings": settings, "storage": storage, "processor": processor,
                          "clock": clock})
        # Flask runs in a daemon thread so it can't keep the process alive after
        # main() returns. threaded=True lets several browser requests run at once;
        # use_reloader=False because the reloader would start a second copy of the program.
        threading.Thread(target=lambda: app.run(host="0.0.0.0", port=args.port, debug=False,
                                                use_reloader=False, threaded=True),
                         name="web", daemon=True).start()
        logging.info("Started: %s at ~%.0f samples/s. Dashboard on port %d.", source.name, source.rate_hz, args.port)
        # Wait with a timeout rather than forever so the main thread wakes up
        # regularly; Python only runs signal handlers in the main thread.
        while not stop_event.wait(0.5):
            pass
        logging.info("Stopping...")
        return 0
    except Exception as exc:
        logging.exception("Startup failed: %s", exc)
        return 1
    # ---------------------------------------------------------------- shutdown
    # Runs on normal stop and on start-up failure. Source is stopped before the
    # processor so no new samples arrive while it closes events; storage is
    # stopped after the processor so its last clip is saved; the GPIOs last.
    finally:
        stop_event.set()
        clock.stop()
        if source:
            source.stop()
        if processor:
            processor.stop()                     # closes open events and saves the last clip
        storage.stop()
        if hw:
            hw.close()


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""AC power quality monitor - ISO ADC 7 (AMC131M03) on a Raspberry Pi.

Run on the Pi (copy this file and the pqmon/, native/ and static/ folders):
    /home/pi/adc-plot-env/bin/python /home/pi/Scripts/pq_monitor.py
then open  http://<pi-ip>:5000  in a browser.

Options:
    --simulate        fake mains signal, no hardware (for trying the pages on a PC)
    --python-reader   skip the fast C reader (~1000 samples/s instead of ~8000)
    --port N          web server port (default 5000)

The code is split into modules in pqmon/ - see pqmon/__init__.py for a map.
"""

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


def open_source(args, settings):
    """Return (source, hardware or None)."""
    from pqmon import sources
    if args.simulate:
        cfg = settings.snapshot()
        return sources.SimulatedSource(TARGET_RATE_HZ, cfg["ratio_l"], cfg["nominal_v"], cfg["nominal_hz"]), None

    from pqmon.hardware import AdcHardware
    hw = AdcHardware()
    try:
        binary = None
        if not args.python_reader:
            try:
                binary = sources.build_c_reader()
            except Exception as exc:
                logging.error("Fast C reader unavailable, using the Python reader: %s", exc)
        target = TARGET_RATE_HZ if binary else FALLBACK_RATE_HZ
        code, rate, probe = hw.probe_and_choose_osr(target)
        logging.info("ADC probe: %.0f samples/s at OSR 4096 -> OSR code %d, ~%.0f samples/s", probe, code, rate)
        hw.configure(code)
        if binary:
            hw.release_spi()                     # the C reader opens the SPI device itself
            return sources.CReaderSource(binary, rate), hw
        hw.spi.max_speed_hz = SPI_HZ_FAST        # Python needs short frames to keep up
        return sources.PythonReaderSource(hw, rate), hw
    except Exception:
        hw.close()
        raise


def main():
    parser = argparse.ArgumentParser(description="AC power quality monitor")
    parser.add_argument("--simulate", action="store_true")
    parser.add_argument("--python-reader", action="store_true")
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()

    if hasattr(time, "tzset"):                   # keep Python's local time = the Pi's timezone
        os.environ.pop("TZ", None)
        time.tzset()

    settings = Settings()
    logs.setup_logging(settings.snapshot()["retention_days"])
    stop_event = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())   # systemctl stop / kill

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
            clock.start()
        app = create_app({"settings": settings, "storage": storage, "processor": processor,
                          "clock": clock, "stop_event": stop_event})
        threading.Thread(target=lambda: app.run(host="0.0.0.0", port=args.port, debug=False,
                                                use_reloader=False, threaded=True),
                         name="web", daemon=True).start()
        logging.info("Started: %s at ~%.0f samples/s. Dashboard on port %d.", source.name, source.rate_hz, args.port)
        while not stop_event.wait(0.5):
            pass
        logging.info("Stopping...")
        return 0
    except Exception as exc:
        logging.exception("Startup failed: %s", exc)
        return 1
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

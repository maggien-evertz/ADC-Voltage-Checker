"""AC power quality monitor for the ISO ADC 7 (AMC131M03) on a Raspberry Pi.

Modules:
    config    constants, file locations and user settings (data/settings.json)
    logs      log files (one per day), log viewer/export/clear helpers
    hardware  GPIO reset and SPI register setup of the ADC, sample-rate probe
    sources   where samples come from: fast C reader, Python reader, simulator
    dsp       signal processing: volts, RMS, frequency, event detection, clips
    storage   SQLite database: continuous recording, events, clips, retention
    asterion  export of a recorded event for the AMETEK Asterion
    clock     internet check, NTP sync and manual date/time of the Pi
    web       Flask web server and JSON API used by the pages in static/
"""

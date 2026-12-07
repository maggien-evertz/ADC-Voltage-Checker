# AC Power Quality Monitor

Records the AC supply through the ISO ADC 7 (AMC131M03) box on a Raspberry Pi 5,
detects sags, swells, interruptions, spikes and high neutral-ground voltage, and
lets you replay any moment of the last 30 days in a browser. Events can be
exported for the AMETEK Asterion to replay into other equipment.

## Running it

Copy these to the Pi (e.g. `/home/pi/Scripts/`), keeping the folder layout:

```
pq_monitor.py   pqmon/   native/   static/
```

Then:

```bash
/home/pi/adc-plot-env/bin/python /home/pi/Scripts/pq_monitor.py
```

and open `http://<pi-ip>:5000` in a browser. Stop with Ctrl+C.

The first start compiles the fast sample reader (`native/adc_reader.c`) with
`gcc`. If gcc is missing it says so in the log and falls back to a slower
Python reader (~1000 samples/s); install it with `sudo apt install gcc`.
The Python packages needed are `flask`, `numpy`, `spidev` and `gpiozero`
(matplotlib is no longer used).

Options: `--simulate` (fake signal, no hardware - also works on a PC),
`--python-reader`, `--port N`.

The old single-file script `iso_adc_withVoltageDis_webview.py` still works and
is untouched; don't run both at once (they share the SPI bus and GPIOs).

## Pages

| Page | What it's for |
|---|---|
| `/` Dashboard | live status, waveform, 10-minute RMS/frequency trends, recent events |
| `/wall` Wall display | full-screen view for a dedicated monitor (button on the dashboard opens it in a new tab; **F** = fullscreen). "Display Options" chooses the panels. |
| `/playback` Playback | day timeline, event list, player (play/pause/scrub/speed), CSV and Asterion export, "Keep" flag |
| `/settings` Settings | calibration, nominal voltage and event limits, retention, Pi date/time and NTP, system status, log |

## How it measures

* CH0 = Line-to-ground, CH1 = Neutral-to-ground (CH2 is not used).
  **Line-Neutral = CH0 - CH1**, which is right on wall power and on the
  Asterion (whose output floats, so Line and Neutral sit at about +/-60 V to ground).
* Divider ratio defaults to 500 for both channels (measured: 120 V wall -> 0.24 V
  at the ADC). Use **Settings -> Calibrate** with a known voltage to refine it.
* ~8000 samples/s. RMS over one cycle, updated every half cycle; frequency from
  zero crossings (average of 10 cycles).
* Events (on Line-Neutral, with 2% hysteresis by default): sag < 90%, swell > 110%,
  interruption < 10% of nominal; spike = instantaneous voltage > 120% of the
  nominal peak; neutral-ground > 5 V. All adjustable on the Settings page.
  A large spike also lifts that cycle's RMS, so it can log a very short swell too.

## What is stored (data/)

* `pqmon.db` (SQLite): continuous recording at ~600 samples/s (about 100 MB/day),
  full-rate clips from 2 s before to 2 s after each event, and the event list.
* `logs/`: one log file per day (events as JSON lines, plus errors).
* `settings.json`: the Settings page values.

Anything older than 30 days is deleted hourly, except events marked **Keep** (and
their clips). If free space drops below 2 GB the oldest recording goes first.

## Asterion export

Playback -> an event -> **Asterion .csv** or **Asterion .abw** downloads a zip
containing only the waveform files in that format, numbered in the order they
first occur in the event (e.g. `EABCD_01.abw` = normal cycle, `EABCD_02.abw` =
the sag). Each is one cycle in Virtual Panels' format: 1024 lines of
`degrees,value` (value 1.0 = full-scale peak of the range set under Settings ->
"Asterion voltage range", default 200 V = 282.8 V), matching the files Virtual
Panels 1.5.8 saves. Cycles that look alike share one file (at most 50 per event).

## Code map

| File | Contents |
|---|---|
| `pq_monitor.py` | start-up: picks the sample source, starts the threads and web server |
| `pqmon/config.py` | constants, file locations, user settings |
| `pqmon/hardware.py` | ADC reset/register setup, sample-rate probe |
| `pqmon/sources.py` | C reader, Python reader, simulator |
| `native/adc_reader.c` | fast SPI polling reader (RDY pin not needed) |
| `pqmon/dsp.py` | volts, RMS, frequency, event detection, clips, recording |
| `pqmon/storage.py` | SQLite database, retention |
| `pqmon/asterion.py` | Asterion export |
| `pqmon/clock.py` | internet check, NTP sync, manual date/time |
| `pqmon/logs.py` | daily log files, log export/clear |
| `pqmon/web.py` | Flask routes / JSON API |
| `static/` | the pages (`*.html`, `js/`, `css/`), uPlot charts and Barlow font |

# AC Power Quality Monitor

Records the AC supply through the ISO ADC 7 (AMC131M03) box on a Raspberry Pi 5,
detects sags, swells, interruptions, brownouts, spikes, distorted (misshapen)
waves and high neutral-ground voltage, and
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
| `/playback` Playback | day timeline (updates live for today; drag to zoom in; hover an event line to see it, click to play it), calendar with days that had events marked, event list, player (play/pause/scrub/speed), CSV and Asterion export, "Keep" flag |
| `/settings` Settings | calibration, nominal voltage and event limits, retention, Pi date/time and NTP, system status, log |

Every page except the wall display has a **Help** button (top right). It explains
the nominal baseline and each event type with the live thresholds, the
measurements, recording and export. **Start walkthrough** steps through each part
of the current page (←/→ or Next/Back, Esc to stop).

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
* Brownout: RMS below 95% for more than 60 s (a sag lasting 60 s also becomes
  a brownout). The event starts when the voltage first went low.
* Distortion (wave shape): a cycle differs in shape from the cycle before by
  more than 8% (notches, clipping, ringing; size and frequency are ignored), or THD over 10
  cycles is above 8%. THD is also shown live on the Dashboard and Wall display.
  Shape/THD aren't checked for ~22 cycles after a sag/swell/interruption starts
  or ends, or after a spike, since those steps are logged already.

## What is stored (data/)

* `pqmon.db` (SQLite): continuous recording at ~600 samples/s (about 100 MB/day),
  full-rate clips from 2 s before to 2 s after each event, and the event list.
* `logs/`: one log file per day (events as JSON lines, plus errors).
* `settings.json`: the Settings page values.

Anything older than 30 days is deleted hourly, except events marked **Keep** (and
their clips). If free space drops below 2 GB the oldest recording goes first.

### The Pi's clock

Everything is stamped with the Pi's clock, and Playback files it under that date.
Without internet the Pi can't sync its clock, and a Pi 5 with no RTC battery
starts up with an old time after being powered off. If the Pi's clock is more
than 2 minutes away from the computer viewing the pages, every page shows a red
bar with a button that sets the Pi to that computer's time (the same as
**Settings -> Set manually**). Recording made while the clock was wrong keeps the
time it was stamped with. A Raspberry Pi RTC battery (or internet access for NTP)
keeps the clock right across restarts.

### Repairing the database

If part of `pqmon.db` gets damaged (usually from power being cut while it was
writing, or a failing SD card/drive), the pages show a **Storage error** pill saying
so. Recording carries on and the readable parts still show, but the timeline has
holes. To repair it, stop the monitor (Ctrl+C), then on the Pi:

```bash
sudo apt install sqlite3                     # once
cd /home/pi/Scripts/data
sqlite3 pqmon.db "PRAGMA quick_check;"       # "ok" means there's nothing to repair
for f in pqmon.db pqmon.db-wal pqmon.db-shm; do [ -e $f ] && mv $f damaged-$f; done
sqlite3 damaged-pqmon.db ".recover" | sqlite3 pqmon.db
sqlite3 pqmon.db "PRAGMA quick_check;"       # should now say "ok"
```

and start the monitor again. `.recover` copies everything that can still be read
into a new `pqmon.db`; delete the `damaged-*` files once it looks right. To start
over with an empty database instead, just move `pqmon.db*` away.

## Asterion export

Playback -> an event -> **Export CSV** or **Export ABW** downloads one file named
after the event's date, time and type (e.g. `2026-12-04_14-32-05_Swell.abw`).
It holds the event's worst cycle (deepest sag/interruption/brownout, highest
swell, largest spike, highest N-G, least sine-like cycle for distortion) in Virtual Panels' format, the same as `test.abw` /
`test2.csv`: the file name, then 1024 lines of `degrees,value` (value 1.0 =
full-scale peak of the range set under Settings -> "Asterion voltage range",
default 200 V = 282.8 V).

To export a different part of the event, open it in the player, set the picker
next to the export buttons to **Cycle at playhead**, move the playhead (scrub bar,
RMS chart or the ◀| |▶ one-cycle steps) and export. The file then holds the cycle
under the playhead and is named after that cycle's time, to the millisecond
(e.g. `2026-12-04_14-32-05-250_Swell.abw`). The buttons in the Events table
always export the worst cycle.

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
| `static/js/help.js` | Help button, help panel and page walkthroughs |

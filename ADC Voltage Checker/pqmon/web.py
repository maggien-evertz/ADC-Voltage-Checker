"""Flask web server: serves the pages in static/ and the JSON API they use.

Pages:  /  (dashboard)   /wall   /playback   /settings
Changes (POST) need the X-Dashboard-Token header; the pages get it from
/api/session. Another website can't read that response, so it can't forge
requests (the dashboard has no login; keep it on a trusted network).
"""

import csv
import hashlib
import io
import logging
import math
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta

import numpy as np
from flask import Flask, Response, jsonify, request

from . import logs
from .asterion import build_export
from .clock import validate_manual_datetime
from .config import STATIC_DIR, TREND_SECONDS
from .dsp import cycle_frequencies, half_cycle_rms

# New random token at every start. A page opened before a restart still holds the old
# one, so its POSTs get 403 "Reload the page" until it is reloaded.
TOKEN = secrets.token_urlsafe(32)
MAX_RANGE_SECONDS = 300                 # longest /api/range request (keeps the JSON reply a sane size)


class NotFound(Exception):
    """Requested event or clip doesn't exist (-> HTTP 404)."""


# ==============================================================================
# helpers
# Small functions shared by the routes below: JSON replies, query-string parsing
# and file downloads.
# ==============================================================================

def clean(value):
    """JSON-safe: NaN/inf -> null, numpy -> Python."""
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, np.ndarray):
        return clean(value.tolist())
    if isinstance(value, (float, np.floating)):
        value = float(value)
        return value if math.isfinite(value) else None
    if isinstance(value, np.integer):
        return int(value)
    return value


def reply(data, status=200):
    """JSON response for the API. no-store: live data must never come from a browser
    or proxy cache. Returns (response, status), which Flask accepts from a route."""
    response = jsonify(clean(data))
    response.headers["Cache-Control"] = "no-store"
    return response, status


def wave_list(array, decimals=2):
    """Waveform -> list of rounded floats (fewer digits = much smaller JSON)."""
    return np.round(np.asarray(array, dtype=np.float64), decimals).tolist()


def arg_float(name):
    """Required finite number from the query string. ValueError -> HTTP 400 (bad_value)."""
    try:
        value = float(request.args[name])
    except (KeyError, ValueError):
        raise ValueError(f"Missing or invalid '{name}'.") from None
    if not math.isfinite(value):
        raise ValueError(f"Invalid '{name}'.")
    return value


def download(content, filename, mimetype):
    """File download. Content-Disposition: attachment makes the browser save it as filename."""
    return Response(content, mimetype=mimetype, headers={
        "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


def csv_download(rows, header, filename):
    """CSV file download; utf-8-sig adds a BOM so Excel opens it as UTF-8."""
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(header)
    writer.writerows(rows)
    return download(output.getvalue().encode("utf-8-sig"), filename, "text/csv")


def tz_offset_s():
    """The Pi's current UTC offset in seconds. The pages show times in Pi local time
    with this, whatever timezone the viewing PC is in."""
    return datetime.now().astimezone().utcoffset().total_seconds()


# ------------------------------------------------------------------ pages
# Each page links ~6 script/style files. If the browser has to re-check all of them with
# the Pi on every page switch, one stalled request (e.g. live.js) leaves the page at "--".
# So links get "?v=<file time>": the browser keeps the file and never asks again, and a
# changed file gets a new address, so updates still show up at once.
# Groups: 1 = 'src="' or 'href="', 2 = '/static/<path>', 3 = '<path>', 4 = closing quote.
# Links that already have a "?" aren't matched and are left as they are.
STATIC_LINK = re.compile(r'((?:src|href)=")(/static/([^"?]+))(")')

# Inline (needs no extra download): if a script/style still fails, or the page is stuck
# loading after 8 s, reload once instead of sitting at "--" (at most once per 30 s).
# How: a capturing "error" listener catches failed <script>/<link> loads (those errors
# don't bubble, hence the capture flag); the time of the last automatic reload is kept in
# sessionStorage (per tab, survives the reload), so a Pi that is really down doesn't
# cause a reload loop. render_page inserts it right after <head>, so it is listening
# before any other file starts loading.
PAGE_GUARD = """<script>
(function () {
	var KEY = "pq.autoReload";
	function reload() {
		var last = +sessionStorage.getItem(KEY) || 0;
		if (Date.now() - last < 30000) return;
		sessionStorage.setItem(KEY, Date.now());
		location.reload();
	}
	addEventListener("error", function (e) {
		var t = e.target;
		if (t && (t.tagName === "SCRIPT" || t.tagName === "LINK")) setTimeout(reload, 300);
	}, true);
	setTimeout(function () { if (document.readyState === "loading") reload(); }, 8000);
})();
</script>"""


def render_page(name):
    """Serve static/<name> with ?v= added to its /static/ links and PAGE_GUARD inserted.

    The HTML itself is "no-cache": the browser keeps a copy but asks the Pi each time
    whether it is still current. The ETag is a hash of the finished text; the browser
    sends it back (If-None-Match), and make_conditional answers "304 Not Modified" with
    no body when it matches. So a page switch costs one tiny request, yet a changed
    page or a changed ?v= link is picked up straight away."""
    text = (STATIC_DIR / name).read_text(encoding="utf-8")

    def version(match):
        """Rewrite one link to .../file?v=<modification time> (0 if the file is missing)."""
        path = STATIC_DIR / match.group(3)
        stamp = int(path.stat().st_mtime) if path.exists() else 0
        return f"{match.group(1)}{match.group(2)}?v={stamp}{match.group(4)}"

    text = STATIC_LINK.sub(version, text).replace("<head>", "<head>\n" + PAGE_GUARD, 1)
    response = Response(text, mimetype="text/html")
    response.headers["Cache-Control"] = "no-cache"
    response.set_etag(hashlib.md5(text.encode()).hexdigest())
    return response.make_conditional(request)


# ==============================================================================
# app
# Flask basics: each @app.get/@app.post function handles one URL. Flask runs them on
# its own threads (pq_monitor.py starts it with threaded=True), so several requests can
# run at once, alongside the processing, storage and clock threads. That is why the
# routes mostly go through settings.snapshot(), storage's short sessions and the
# processor's and clock's methods, which take their own locks.
# Errors: a ValueError raised in a route becomes HTTP 400 and NotFound becomes 404,
# both as {"error": message}, which PQ.api (common.js) shows to the user.
# ==============================================================================

def create_app(ctx):
    """ctx: dict with settings, storage, processor, clock.
    Builds the Flask app; the routes are defined inside so they can use these objects."""
    app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024       # POST bodies are small JSON; refuse anything over 16 KB
    settings, storage, processor, clock = ctx["settings"], ctx["storage"], ctx["processor"], ctx["clock"]

    # ---------------------------------------------------------------- every request
    @app.before_request
    def check_token():
        """Runs before every route. Notes the start time (for the slow-request log) and
        rejects any POST without the right X-Dashboard-Token header.

        Why: the dashboard has no login, so without this any other web page open in the
        same browser could submit a form to the Pi (e.g. delete all events). A plain form
        or cross-site request can't add a custom header, and another site can't read
        /api/session to learn the token. compare_digest compares in constant time, so
        the token can't be guessed from how long the check takes. GETs only read."""
        request.started = time.monotonic()
        if request.method == "POST":
            sent = request.headers.get("X-Dashboard-Token", "")
            if not secrets.compare_digest(sent.encode(), TOKEN.encode()):
                return reply({"error": "Invalid request token. Reload the page."}, 403)
        return None                                  # None = carry on to the route

    @app.after_request
    def finish(response):
        """Runs after every route: sets cache lifetimes for /static/ files and logs
        requests slower than 2 s (a sign the Pi or SD card is struggling)."""
        # page files linked with ?v= (see render_page) never change at that address: keep a year.
        # Fonts (linked from the CSS without ?v=) and the chart library: keep a week.
        if request.path.startswith("/static/") and response.status_code == 200:
            if "v" in request.args:
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            elif request.path.startswith(("/static/fonts/", "/static/vendor/")):
                response.headers["Cache-Control"] = "public, max-age=604800"
        took = time.monotonic() - getattr(request, "started", time.monotonic())
        if took > 2.0:
            logging.warning("Slow web request: %s %s took %.1f s", request.method, request.full_path.rstrip("?"), took)
        return response

    @app.errorhandler(ValueError)
    def bad_value(exc):
        """Any ValueError (bad input, failed float()/strptime, settings validation)
        -> 400 with its message."""
        return reply({"error": str(exc)}, 400)

    @app.errorhandler(sqlite3.DatabaseError)
    def database_damaged(exc):
        """A read hit a damaged part of the database file: 500 with a plain message,
        and the Storage error pill on every page from then on (storage.note_damage)."""
        try:
            storage.note_damage(exc)
        except sqlite3.DatabaseError:
            logging.exception("Database error")         # not damage, e.g. "database is locked"
            return reply({"error": f"Database error: {exc}"}, 500)
        return reply({"error": storage.damaged}, 500)

    # ---------------------------------------------------------------- pages
    # One URL per HTML page. "page=page" freezes each loop value in its own lambda
    # (otherwise every route would serve the last page); the endpoint names must be unique.
    for route, page in (("/", "index.html"), ("/wall", "wall.html"),
                        ("/playback", "playback.html"), ("/settings", "settings.html")):
        app.add_url_rule(route, "page_" + page.split(".")[0], (lambda page=page: render_page(page)))

    @app.get("/api/session")
    def session():
        """The POST token (see check_token). common.js fetches it once per page load."""
        return reply({"token": TOKEN})

    # ---------------------------------------------------------------- live data
    @app.get("/api/live")
    def live():
        """Polled by the Dashboard, Wall and Playback: present readings, status, active
        events and today's counts (processor.live()), plus the Pi's clock ("now", which
        the pages compare with the computer's clock) and UTC offset, any storage error
        and the settings the pages display."""
        cfg = settings.snapshot()
        data = processor.live()
        data.update(
            now=time.time(), tz_offset_s=tz_offset_s(), storage_error=storage.problem,
            settings={k: cfg[k] for k in ("site_name", "nominal_v", "nominal_hz", "sag_pct", "swell_pct",
                                          "interruption_pct", "spike_pct", "thd_pct")},
        )
        return reply(data)

    @app.get("/api/scope")
    def scope():
        """Waveform panel (dashboard/wall): the last 3 cycles of L-N, L-G, N-G in volts,
        aligned to a rising zero crossing. {"ln": []} until enough samples exist."""
        return reply(processor.scope() or {"ln": []})

    @app.get("/api/trend")
    def trend():
        """Trend charts (dashboard/wall): 50 ms summary rows [time, min RMS, max RMS,
        frequency] for the last 10 minutes, thinned out evenly."""
        rows = processor.trend_rows(TREND_SECONDS)
        step = max(1, len(rows) // 1500)           # at most ~1500 points per chart
        return reply({"rows": [[round(r[0], 3), r[1], r[2], r[3]] for r in rows[::step]]})

    # ---------------------------------------------------------------- events
    @app.get("/api/events")
    def events():
        """Dashboard's recent-events list: the newest ?limit= events (default 500, max 2000)."""
        limit = min(2000, int(request.args.get("limit", 500)))
        return reply({"events": storage.list_events(limit=limit)})

    @app.get("/api/events/unacked")
    def unacked():
        """Dashboard's "unacknowledged" view: up to 20 unacked events from the last 7 days."""
        return reply({"events": storage.unacked(time.time() - 7 * 86400)})

    @app.post("/api/events/ack-all")
    def ack_all():
        """Dashboard's Ack all button: acknowledge every event; returns how many changed."""
        return reply({"changed": storage.ack_all()})

    @app.post("/api/events/delete-all")
    def delete_all_events():
        """Delete all events button (common.js). Needs {"confirmed": true}; Keep events stay
        unless "include_kept": true. Events still in progress are never deleted, and the
        processor drops the deleted ones from its live lists and recounts today.
        The deletion is written to the log. Returns {deleted, remaining}."""
        body = request.get_json(silent=True) or {}
        if body.get("confirmed") is not True:
            raise ValueError("Deleting all events must be confirmed.")
        include_kept = body.get("include_kept") is True
        deleted, remaining = storage.delete_events(include_kept, processor.active_event_ids())
        processor.forget_deleted_events()
        logs.log_event({"event": "EVENTS_DELETED", "deleted": deleted, "including_kept": include_kept,
                        "remaining": remaining})
        return reply({"deleted": deleted, "remaining": remaining})

    @app.post("/api/events/<event_id>")
    def event_flags(event_id):
        """Set one event's flags: {"keep": bool} (Playback's Keep box) and/or
        {"ack": bool} (dashboard acknowledge). 404 if the row isn't in the database yet."""
        body = request.get_json(silent=True) or {}
        changed = storage.set_event_flags(event_id, keep=body.get("keep"), ack=body.get("ack"))
        if not changed:
            return reply({"error": "Event not found (it may still be in progress; try again in a second)."}, 404)
        return reply({"ok": True})

    def event_and_clip(event_id):
        """Shared by the clip and export routes: (event, clip) or NotFound (-> 404)."""
        event = storage.get_event(event_id)
        if not event:
            raise NotFound("Event not found.")
        clip = storage.get_clip(event["clip_id"])
        if not clip:
            raise NotFound("This event's waveform clip isn't saved yet (it is written 2 s after the "
                              "event ends) or was deleted.")
        return event, clip

    @app.errorhandler(NotFound)
    def not_found(exc):
        return reply({"error": str(exc)}, 404)

    @app.get("/api/events/<event_id>/clip")
    def event_clip(event_id):
        """Playback player for one event: the full-rate clip (L-N = L-G - N-G, L-G, N-G)
        plus half-cycle RMS and per-cycle frequency worked out from it, with times in
        seconds from the clip start."""
        event, clip = event_and_clip(event_id)
        cfg = settings.snapshot()
        ln = clip["lg"].astype(np.float64) - clip["ng"]
        rms_t, rms = half_cycle_rms(ln, clip["rate"], cfg["nominal_hz"])
        f_t, freq = cycle_frequencies(ln, clip["rate"], cfg["nominal_v"])
        return reply({
            "event": event, "t0": clip["t0"], "rate": clip["rate"], "truncated": clip["truncated"],
            "ln": wave_list(ln), "lg": wave_list(clip["lg"]), "ng": wave_list(clip["ng"]),
            "rms": {"t": wave_list(rms_t, 5), "v": wave_list(rms, 3)},
            "freq": {"t": wave_list(f_t, 5), "v": wave_list(freq, 4)},
        })

    @app.get("/api/events/<event_id>/export")
    def event_export(event_id):
        """Asterion export download (asterion.py): one cycle as ?format=abw (default) or
        csv. Without ?at= it is the event's worst cycle; with ?at= (epoch seconds, the
        Playback "Cycle at playhead" choice) the cycle at that time."""
        event, clip = event_and_clip(event_id)
        at = arg_float("at") if "at" in request.args else None
        content, filename = build_export(event, clip, settings.snapshot(), request.args.get("format", "abw"), at)
        return download(content.encode("ascii"), filename, "text/plain")

    # ---------------------------------------------------------------- continuous recording
    @app.get("/api/day")
    def day():
        """Playback day timeline for ?date=YYYY-MM-DD (Pi local day): buckets from
        storage.overview() and that day's events (up to 2000). Normally 1-minute buckets
        for the whole day; a zoomed-in timeline sends &from=&to= (epoch s, within the
        day) and a smaller &bucket= (seconds, 1..3600) to get more detail."""
        date = datetime.strptime(request.args.get("date", ""), "%Y-%m-%d")
        t0 = date.timestamp()
        t1 = (date + timedelta(days=1)).timestamp()
        start = max(t0, arg_float("from")) if "from" in request.args else t0
        end = min(t1, arg_float("to")) if "to" in request.args else t1
        bucket = min(3600.0, max(1.0, arg_float("bucket"))) if "bucket" in request.args else 60.0
        return reply({"t0": t0, "t1": t1, "bucket": bucket, "buckets": storage.overview(start, end, bucket),
                      "events": storage.list_events(t0, t1, 2000)})

    @app.get("/api/event-days")
    def event_days():
        """Playback calendar for ?month=YYYY-MM (Pi local): {"days": {"YYYY-MM-DD":
        {kind: count}}} for each day of that month that had events."""
        first = datetime.strptime(request.args.get("month", ""), "%Y-%m")
        following = datetime(first.year + first.month // 12, first.month % 12 + 1, 1)
        return reply({"days": storage.event_days(first.timestamp(), following.timestamp())})

    @app.get("/api/range")
    def recording_range():
        """Playback player for the continuous recording, ?t0=&t1= epoch seconds (up to
        MAX_RANGE_SECONDS): waveform segments (a gap starts a new one), the 50 ms
        summaries, and events starting from 60 s before t0 (so an event that began just
        before the range still shows)."""
        t0, t1 = arg_float("t0"), arg_float("t1")
        if not 0 < t1 - t0 <= MAX_RANGE_SECONDS:
            raise ValueError(f"Choose a range of up to {MAX_RANGE_SECONDS} s.")
        segments, summary = storage.segments(t0, t1)
        return reply({
            "t0": t0, "t1": t1, "summary": summary,
            "segments": [{"t0": s["t0"], "rate": s["rate"], "ln": wave_list(s["lg"] - s["ng"]),
                          "lg": wave_list(s["lg"]), "ng": wave_list(s["ng"])} for s in segments],
            "events": storage.list_events(t0 - 60, t1, 200),
        })

    @app.get("/api/range.csv")
    def recording_range_csv():
        """Playback's Export CSV for the continuous recording: one row per stored sample
        (~600/s) in [t0, t1), with Pi local time, epoch seconds, L-N, L-G and N-G."""
        t0, t1 = arg_float("t0"), arg_float("t1")
        if not 0 < t1 - t0 <= MAX_RANGE_SECONDS:
            raise ValueError(f"Choose a range of up to {MAX_RANGE_SECONDS} s.")
        segments, _ = storage.segments(t0, t1)
        rows = []
        for s in segments:
            for i in range(len(s["lg"])):
                t = s["t0"] + i / s["rate"]
                if t0 <= t < t1:
                    rows.append([datetime.fromtimestamp(t).isoformat(timespec="milliseconds"), f"{t:.4f}",
                                 f"{s['lg'][i] - s['ng'][i]:.2f}", f"{s['lg'][i]:.2f}", f"{s['ng'][i]:.2f}"])
        stamp = datetime.fromtimestamp(t0).strftime("%Y%m%d_%H%M%S")
        return csv_download(rows, ["local_time", "epoch_s", "line_neutral_v", "line_ground_v", "neutral_ground_v"],
                            f"recording_{stamp}.csv")

    # ---------------------------------------------------------------- settings and calibration
    @app.get("/api/settings")
    def get_settings():
        """All current settings (Settings page form, Help panel thresholds)."""
        return reply({"settings": settings.snapshot()})

    @app.post("/api/settings")
    def set_settings():
        """Settings page auto-save: send only the changed fields. settings.update()
        validates, saves settings.json and raises ValueError (-> 400) for a bad value.
        Returns the full settings after the change."""
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError("Send the settings as JSON.")
        return reply({"settings": settings.update(body), "message": "Settings saved."})

    def present_ln_rms():
        """L-N RMS averaged over the last 2 s, for Calibrate and "use as nominal"."""
        measured = processor.measured_ln_rms(2.0)
        if not measured or measured < 1:
            raise ValueError("No usable voltage is being measured right now.")
        return measured

    @app.post("/api/calibrate")
    def calibrate():
        """Settings -> Calibrate: {"actual_v": true L-N voltage from a meter}. Compares it
        with the L-N RMS measured over the last 2 s and scales both divider ratios by the
        factor (L-N = L-G - N-G, so that scales L-N by exactly that factor)."""
        body = request.get_json(silent=True) or {}
        actual = float(body.get("actual_v", "nan"))
        if not 1 <= actual <= 1000:
            raise ValueError("Enter the true Line-Neutral voltage (1-1000 V).")
        measured = present_ln_rms()
        cfg = settings.snapshot()
        factor = actual / measured
        new = settings.update({"ratio_l": cfg["ratio_l"] * factor, "ratio_n": cfg["ratio_n"] * factor})
        return reply({"settings": new, "message": f"Measured {measured:.2f} V, true {actual:.2f} V: both channel "
                      f"ratios scaled by {factor:.4f} (CH0 {new['ratio_l']:.1f}, CH1 {new['ratio_n']:.1f})."})

    @app.post("/api/nominal-from-current")
    def nominal_from_current():
        """Settings button: make the present L-N RMS (2 s average) the nominal voltage,
        which all the event limits are percentages of."""
        measured = present_ln_rms()
        new = settings.update({"nominal_v": round(measured, 2)})
        return reply({"settings": new, "message": f"Nominal voltage set to {measured:.2f} V."})

    @app.get("/api/system")
    def system():
        """Settings page, polled every 2 s: database/disk figures (storage.stats(), partly
        cached for 15 s), the live status, the Pi's time and UTC offset and the
        clock/internet status ("network", from clock.py)."""
        return reply({"storage": storage.stats(), "live": processor.live(), "now": time.time(),
                      "tz_offset_s": tz_offset_s(), "network": clock.snapshot()})

    # ---------------------------------------------------------------- Pi clock
    # These only queue the work for ClockManager's thread (clock.py) and answer
    # 202 Accepted at once, or 409 Conflict if another clock request is running or the
    # cooldown hasn't passed. The page follows progress via "network" in /api/system.
    @app.post("/api/clock/sync")
    def clock_sync():
        """Sync time button: turn NTP back on and force a fresh NTP sync."""
        body = request.get_json(silent=True) or {}
        if body.get("confirmed") is not True:
            raise ValueError("Confirm the time synchronization request.")
        error = clock.request("sync")
        return reply({"error": error}, 409) if error else reply({"message": "Checking internet and synchronizing..."}, 202)

    @app.post("/api/clock/manual")
    def clock_manual():
        """Set date/time manually dialog: {"local_datetime": "YYYY-MM-DDTHH:MM:SS"} in Pi
        local time. Checked here first so a bad value gets a 400 straight away."""
        body = request.get_json(silent=True) or {}
        if body.get("confirmed") is not True:
            raise ValueError("Confirmation is required before changing the Pi system clock.")
        local = validate_manual_datetime(body.get("local_datetime"))
        error = clock.request("set_manual", local)
        return reply({"error": error}, 409) if error else reply({"message": "Manual date/time change queued."}, 202)

    # ---------------------------------------------------------------- logs
    @app.get("/api/logs")
    def log_tail():
        """Settings page log box: the last 80 lines of today's log."""
        return reply({"logs": logs.read_tail(80)})

    @app.get("/api/logs/export")
    def log_export():
        """Log download, ?format=txt (all files joined as they are) or csv (logs.to_csv)."""
        fmt = request.args.get("format", "txt")
        if fmt not in ("txt", "csv"):
            raise ValueError("Choose txt or csv.")
        snapshot = logs.read_all()
        content = snapshot if fmt == "txt" else logs.to_csv(snapshot)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return download(content, f"pqmon-log_{stamp}.{fmt}", "text/plain" if fmt == "txt" else "text/csv")

    @app.post("/api/logs/clear")
    def log_clear():
        """Clear log button: empties the log files only, not the database."""
        if (request.get_json(silent=True) or {}).get("confirmed") is not True:
            raise ValueError("Explicit confirmation is required before clearing the log.")
        logs.clear_all()
        return reply({"message": "Log cleared. Recorded events and waveforms were not affected."})

    return app

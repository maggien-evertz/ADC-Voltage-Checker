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
import time
from datetime import datetime, timedelta

import numpy as np
from flask import Flask, Response, jsonify, request

from . import logs
from .asterion import build_export
from .clock import validate_manual_datetime
from .config import STATIC_DIR
from .dsp import EVENT_KINDS, cycle_frequencies, half_cycle_rms

TOKEN = secrets.token_urlsafe(32)
MAX_RANGE_SECONDS = 300
MAX_RANGE_CSV_SECONDS = 600


class NotFound(Exception):
    """Requested event or clip doesn't exist (-> HTTP 404)."""


# ==============================================================================
# helpers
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
    response = jsonify(clean(data))
    response.headers["Cache-Control"] = "no-store"
    return response, status


def wave_list(array, decimals=2):
    return np.round(np.asarray(array, dtype=np.float64), decimals).tolist()


def arg_float(name):
    try:
        value = float(request.args[name])
    except (KeyError, ValueError):
        raise ValueError(f"Missing or invalid '{name}'.") from None
    if not math.isfinite(value):
        raise ValueError(f"Invalid '{name}'.")
    return value


def csv_download(rows, header, filename):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(header)
    writer.writerows(rows)
    return Response(output.getvalue().encode("utf-8-sig"), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


def tz_offset_s():
    return datetime.now().astimezone().utcoffset().total_seconds()


# ------------------------------------------------------------------ pages
# Each page links ~6 script/style files. If the browser has to re-check all of them with
# the Pi on every page switch, one stalled request (e.g. live.js) leaves the page at "--".
# So links get "?v=<file time>": the browser keeps the file and never asks again, and a
# changed file gets a new address, so updates still show up at once.
STATIC_LINK = re.compile(r'((?:src|href)=")(/static/([^"?]+))(")')

# Inline (needs no extra download): if a script/style still fails, or the page is stuck
# loading after 8 s, reload once instead of sitting at "--" (at most once per 30 s).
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
    text = (STATIC_DIR / name).read_text(encoding="utf-8")

    def version(match):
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
# ==============================================================================

def create_app(ctx):
    """ctx: dict with settings, storage, processor, clock, stop_event."""
    app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    settings, storage, processor, clock = ctx["settings"], ctx["storage"], ctx["processor"], ctx["clock"]

    @app.before_request
    def check_token():
        request.started = time.monotonic()
        if request.method == "POST":
            sent = request.headers.get("X-Dashboard-Token", "")
            if not secrets.compare_digest(sent.encode(), TOKEN.encode()):
                return reply({"error": "Invalid request token. Reload the page."}, 403)
        return None

    @app.after_request
    def finish(response):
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
        return reply({"error": str(exc)}, 400)

    # ---------------------------------------------------------------- pages
    for route, page in (("/", "index.html"), ("/wall", "wall.html"),
                        ("/playback", "playback.html"), ("/settings", "settings.html")):
        app.add_url_rule(route, "page_" + page.split(".")[0], (lambda page=page: render_page(page)))

    @app.get("/api/session")
    def session():
        return reply({"token": TOKEN})

    # ---------------------------------------------------------------- live data
    @app.get("/api/live")
    def live():
        cfg = settings.snapshot()
        data = processor.live()
        data.update(
            pi_time=datetime.now().astimezone().isoformat(timespec="seconds"), now=time.time(),
            tz_offset_s=tz_offset_s(), network=clock.snapshot(), storage_error=storage.error,
            settings={k: cfg[k] for k in ("site_name", "nominal_v", "nominal_hz", "sag_pct", "swell_pct",
                                          "interruption_pct", "spike_pct", "ng_warn_v")},
        )
        return reply(data)

    @app.get("/api/scope")
    def scope():
        return reply(processor.scope() or {"ln": []})

    @app.get("/api/trend")
    def trend():
        seconds = min(3600.0, float(request.args.get("seconds", 600)))
        rows = processor.trend_rows(seconds)
        step = max(1, len(rows) // 1500)           # at most ~1500 points per chart
        return reply({"rows": [[round(r[0], 3), r[1], r[2], r[3], r[4]] for r in rows[::step]]})

    # ---------------------------------------------------------------- events
    @app.get("/api/events")
    def events():
        kinds = [k for k in request.args.get("kinds", "").split(",") if k in EVENT_KINDS]
        t0 = float(request.args["from"]) if "from" in request.args else None
        t1 = float(request.args["to"]) if "to" in request.args else None
        limit = min(2000, int(request.args.get("limit", 500)))
        return reply({"events": storage.list_events(t0, t1, kinds, limit)})

    @app.get("/api/events/unacked")
    def unacked():
        return reply({"events": storage.unacked(time.time() - 7 * 86400)})

    @app.post("/api/events/ack-all")
    def ack_all():
        return reply({"changed": storage.ack_all()})

    @app.post("/api/events/delete-all")
    def delete_all_events():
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
        body = request.get_json(silent=True) or {}
        changed = storage.set_event_flags(event_id, keep=body.get("keep"), ack=body.get("ack"))
        if not changed:
            return reply({"error": "Event not found (it may still be in progress; try again in a second)."}, 404)
        return reply({"ok": True})

    def event_and_clip(event_id):
        event = storage.get_event(event_id)
        if not event:
            raise NotFound("Event not found.")
        clip = storage.get_clip(event["clip_id"]) if event["clip_id"] else None
        if not clip:
            raise NotFound("This event's waveform clip isn't saved yet (it is written 2 s after the "
                              "event ends) or was deleted.")
        return event, clip

    @app.errorhandler(NotFound)
    def not_found(exc):
        return reply({"error": str(exc)}, 404)

    @app.get("/api/events/<event_id>/clip")
    def event_clip(event_id):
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
        event, clip = event_and_clip(event_id)
        at = arg_float("at") if "at" in request.args else None
        content, filename = build_export(event, clip, settings.snapshot(), request.args.get("format", "abw"), at)
        return Response(content.encode("ascii"), mimetype="text/plain", headers={
            "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})

    # ---------------------------------------------------------------- continuous recording
    @app.get("/api/day")
    def day():
        date = datetime.strptime(request.args.get("date", ""), "%Y-%m-%d")
        t0 = date.timestamp()
        t1 = (date + timedelta(days=1)).timestamp()
        return reply({"t0": t0, "t1": t1, "buckets": storage.overview(t0, t1, 60.0),
                      "events": storage.list_events(t0, t1, None, 2000)})

    @app.get("/api/range")
    def recording_range():
        t0, t1 = arg_float("t0"), arg_float("t1")
        if not 0 < t1 - t0 <= MAX_RANGE_SECONDS:
            raise ValueError(f"Choose a range of up to {MAX_RANGE_SECONDS} s.")
        segments, summary = storage.segments(t0, t1)
        return reply({
            "t0": t0, "t1": t1, "summary": summary,
            "segments": [{"t0": s["t0"], "rate": s["rate"], "ln": wave_list(s["lg"] - s["ng"]),
                          "lg": wave_list(s["lg"]), "ng": wave_list(s["ng"])} for s in segments],
            "events": storage.list_events(t0 - 60, t1, None, 200),
        })

    @app.get("/api/range.csv")
    def recording_range_csv():
        t0, t1 = arg_float("t0"), arg_float("t1")
        if not 0 < t1 - t0 <= MAX_RANGE_CSV_SECONDS:
            raise ValueError(f"Choose a range of up to {MAX_RANGE_CSV_SECONDS} s.")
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
        return reply({"settings": settings.snapshot()})

    @app.post("/api/settings")
    def set_settings():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError("Send the settings as JSON.")
        return reply({"settings": settings.update(body), "message": "Settings saved."})

    @app.post("/api/calibrate")
    def calibrate():
        body = request.get_json(silent=True) or {}
        actual = float(body.get("actual_v", "nan"))
        if not 1 <= actual <= 1000:
            raise ValueError("Enter the true Line-Neutral voltage (1-1000 V).")
        measured = processor.measured_ln_rms(2.0)
        if not measured or measured < 1:
            raise ValueError("No usable voltage is being measured right now.")
        cfg = settings.snapshot()
        factor = actual / measured
        new = settings.update({"ratio_l": cfg["ratio_l"] * factor, "ratio_n": cfg["ratio_n"] * factor})
        return reply({"settings": new, "message": f"Measured {measured:.2f} V, true {actual:.2f} V: both channel "
                      f"ratios scaled by {factor:.4f} (CH0 {new['ratio_l']:.1f}, CH1 {new['ratio_n']:.1f})."})

    @app.post("/api/nominal-from-current")
    def nominal_from_current():
        measured = processor.measured_ln_rms(2.0)
        if not measured or measured < 1:
            raise ValueError("No usable voltage is being measured right now.")
        new = settings.update({"nominal_v": round(measured, 2)})
        return reply({"settings": new, "message": f"Nominal voltage set to {measured:.2f} V."})

    @app.get("/api/system")
    def system():
        return reply({"storage": storage.stats(), "live": processor.live(), "rate": processor.rate,
                      "tz_offset_s": tz_offset_s()})

    # ---------------------------------------------------------------- Pi clock
    @app.post("/api/clock/sync")
    def clock_sync():
        body = request.get_json(silent=True) or {}
        if body.get("confirmed") is not True:
            raise ValueError("Confirm the time synchronization request.")
        error = clock.request("sync")
        return reply({"error": error}, 409) if error else reply({"message": "Checking internet and synchronizing..."}, 202)

    @app.post("/api/clock/manual")
    def clock_manual():
        body = request.get_json(silent=True) or {}
        if body.get("confirmed") is not True:
            raise ValueError("Confirmation is required before changing the Pi system clock.")
        local = validate_manual_datetime(body.get("local_datetime"))
        error = clock.request("set_manual", local)
        return reply({"error": error}, 409) if error else reply({"message": "Manual date/time change queued."}, 202)

    # ---------------------------------------------------------------- logs
    @app.get("/api/logs")
    def log_tail():
        return reply({"logs": logs.read_tail(80)})

    @app.get("/api/logs/export")
    def log_export():
        fmt = request.args.get("format", "txt")
        if fmt not in ("txt", "csv"):
            raise ValueError("Choose txt or csv.")
        snapshot = logs.read_all()
        content = snapshot if fmt == "txt" else logs.to_csv(snapshot)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return Response(content, mimetype="text/plain" if fmt == "txt" else "text/csv", headers={
            "Content-Disposition": f'attachment; filename="pqmon-log_{stamp}.{fmt}"', "Cache-Control": "no-store"})

    @app.post("/api/logs/clear")
    def log_clear():
        if (request.get_json(silent=True) or {}).get("confirmed") is not True:
            raise ValueError("Explicit confirmation is required before clearing the log.")
        logs.clear_all()
        return reply({"message": "Log cleared. Recorded events and waveforms were not affected."})

    return app

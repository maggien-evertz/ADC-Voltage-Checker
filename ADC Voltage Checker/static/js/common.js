/* Shared helpers for every page: API calls, Pi-local time formatting, header.
   Loaded first on every page. Everything is hung on one global object, PQ, so the
   other scripts (charts.js, live.js, playback.js, settings.js, help.js) can use it. */
"use strict";

const PQ = (window.PQ = window.PQ || {});

// Event types as the server names them -> text shown on the pages, and their colour variable in app.css.
PQ.KIND_LABEL = { SAG: "Sag", SWELL: "Swell", INTERRUPTION: "Interruption", BROWNOUT: "Brownout", SPIKE: "Spike",
	NG_HIGH: "Neutral-Ground High", DISTORTION: "Distortion" };
PQ.KIND_COLOR = { SAG: "--sag", SWELL: "--swell", INTERRUPTION: "--interruption", BROWNOUT: "--brownout", SPIKE: "--spike",
	NG_HIGH: "--ng", DISTORTION: "--distortion" };
PQ.KIND_ORDER = ["SAG", "SWELL", "INTERRUPTION", "BROWNOUT", "SPIKE", "NG_HIGH", "DISTORTION"];
// Pi's offset from UTC in seconds. Starts as the browser's own offset as a guess; the pages
// replace it with the Pi's real offset (tz_offset_s from /api/live or /api/system).
PQ.tzOffset = -new Date().getTimezoneOffset() * 60;   // replaced by the Pi's offset from /api/live

// ---------------------------------------------------------------- API
// Every request to the Pi goes through PQ.api(). Changes (POST) must carry the
// X-Dashboard-Token header or the server answers 403 (see check_token in pqmon/web.py).
// The token comes from GET /api/session. Another website can't read that reply, so it
// can't forge changes. The promise is kept, so the token is fetched only once per page
// load. The server makes a new token each time it starts, so after a Pi/server restart
// a POST fails with "Invalid request token. Reload the page." until the page is reloaded.
let tokenPromise = null;
const token = () => (tokenPromise ||= fetch("/api/session", { cache: "no-store" }).then((r) => r.json()).then((d) => d.token));

const inFlight = new Set();             // polling requests still waiting for the Pi (see wake-up below)
let pollStarting = false;               // true while a poller is starting its request

/** Call a JSON API route on the Pi and return the parsed reply.
    GET by default; any other method sends `body` as JSON with the token header.
    Throws an Error with the server's "error" text on a non-2xx reply.
    Each call has its own AbortController: it cancels the request after `timeout` ms
    (so a hung connection can't leave the page waiting forever), and wake() below
    uses it to cancel stuck background polls. */
PQ.api = async function (path, { method = "GET", body, timeout = 10000 } = {}) {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), timeout);
	if (pollStarting) inFlight.add(controller);   // only background polls; never a load or save the user started
	const sent = Date.now();
	try {
		const headers = {};
		if (method !== "GET") {
			headers["X-Dashboard-Token"] = await token();
			headers["Content-Type"] = "application/json";
		}
		const response = await fetch(path, {
			method, headers, cache: "no-store", signal: controller.signal,
			body: body === undefined ? undefined : JSON.stringify(body),
		});
		const data = await response.json().catch(() => ({}));   // non-JSON reply (e.g. proxy error page) -> {}
		if (!response.ok) throw new Error(data.error || "HTTP " + response.status);
		// /api/live and /api/system include the Pi's clock: note how far it is from this computer's
		if (typeof data.tz_offset_s === "number") PQ.tzOffset = data.tz_offset_s;
		if (typeof data.now === "number" && method === "GET") PQ.noteClock(data.now, (sent + Date.now()) / 2000);
		return data;
	} catch (err) {
		if (controller.signal.reason === "wake") {          // cancelled by the wake-up below, not the Pi's fault
			const retry = new Error("Retrying after the page woke up.");
			retry.wake = true;
			throw retry;
		}
		if (err.name === "AbortError") throw new Error("The Pi didn't answer in time.");
		throw err;
	} finally {
		clearTimeout(timer);
		inFlight.delete(controller);
	}
};

// ---------------------------------------------------------------- polling
// The pages have no push connection to the Pi; they ask for fresh data on a timer.
/** Run fn now and then every ms, waiting for each run to finish (no pile-up).
    While the tab is hidden it slows to every 5 s; when it's shown again it runs at once.
    The next run is scheduled only after the last one ends, so a slow Pi never gets a
    queue of overlapping requests. Slowing down in hidden tabs saves the Pi work when
    nobody is looking. Returns a function that stops the poller.
    p.kick() runs it again right away (used by wake()); if a run is in progress it
    sets p.again so the next run starts with no delay. */
const pollers = new Set();
PQ.poll = function (fn, ms) {
	const p = { timer: null, running: false, again: false, stopped: false };
	const tick = async () => {
		clearTimeout(p.timer);
		if (p.stopped || p.running) return;
		p.running = true;
		try {
			pollStarting = true;
			// fn's first PQ.api call starts in here, so it gets marked. Only that first
			// (synchronous) part is marked; anything fn awaits later is not.
			const run = fn();
			pollStarting = false;
			await run;
		} catch (err) {
			if (!err.wake) console.warn(err);
		} finally {
			pollStarting = false;
		}
		p.running = false;
		if (p.stopped) return;
		const delay = p.again ? 0 : document.hidden ? Math.max(ms, 5000) : ms;
		p.again = false;
		p.timer = setTimeout(tick, delay);
	};
	p.kick = () => { if (p.running) p.again = true; else tick(); };
	pollers.add(p);
	tick();
	return () => { p.stopped = true; clearTimeout(p.timer); pollers.delete(p); };
};

// Wake-up: browsers pause or slow down pages in background tabs (Edge "sleeping tabs",
// Chrome throttling, back/forward cache, laptop sleep). Coming back, requests can be
// stuck on a dead connection and timers can be far in the future, so the page looked
// frozen until a refresh. Instead: cancel anything stuck and refresh everything now.
// Only background polls are cancelled (aborted with reason "wake", which PQ.api turns
// into a quiet retry); a load or save the user clicked is left alone.
let lastWake = 0;
/** Cancel stuck polls and run every poller now. Several of the events below can
    fire together on one wake-up, so repeats within 500 ms are ignored. */
function wake() {
	if (document.hidden || Date.now() - lastWake < 500) return;
	lastWake = Date.now();
	for (const controller of inFlight) controller.abort("wake");
	for (const p of pollers) p.kick();
}
document.addEventListener("visibilitychange", wake);
document.addEventListener("resume", wake);              // page un-frozen (Chrome/Edge page lifecycle)
window.addEventListener("pageshow", (e) => { if (e.persisted) wake(); });   // restored by Back/Forward
window.addEventListener("online", wake);

// ---------------------------------------------------------------- downloads, messages, delete all
/** Trigger a file download from a same-origin URL (keeps the page).
    Used for the export routes (/api/events/<id>/export, /api/range.csv, /api/logs/export),
    which reply with a "Content-Disposition: attachment" file. */
PQ.download = function (url) {
	const link = document.createElement("a");
	link.href = url;
	link.download = "";
	document.body.appendChild(link);
	link.click();
	link.remove();
};

/** Short message that pops up at the top of the page and fades away.
    ok = false shows it in red and keeps it up longer (6 s instead of 2.5 s).
    The #toast element is created on first use; its look is in app.css (.toast). */
let toastTimer = null;
PQ.toast = function (text, ok = true) {
	let el = document.getElementById("toast");
	if (!el) {
		el = document.createElement("div");
		el.id = "toast";
		el.setAttribute("role", "status");
		document.body.appendChild(el);
	}
	el.className = "toast " + (ok ? "ok" : "err");
	el.textContent = (ok ? "✔ " : "✖ ") + text;
	void el.offsetWidth;                 // restart the slide-in if it's already showing
	el.classList.add("show");
	clearTimeout(toastTimer);
	toastTimer = setTimeout(() => el.classList.remove("show"), ok ? 2500 : 6000);
};

/** "Delete all events..." (Dashboard, Playback, Settings): confirm, delete, tell the page.
    Pages listen for the "pq:events-deleted" event to refresh their lists.
    Calls POST /api/events/delete-all with confirmed: true (the server refuses without it).
    The dialog is built here each time and removed again when it closes. */
PQ.deleteAllEvents = function () {
	const dialog = document.createElement("dialog");
	dialog.innerHTML = `
		<h3>Delete all events?</h3>
		<p>This permanently deletes every recorded event and its full-rate waveform clip. It can't be undone.</p>
		<p class="hint">The continuous recording stays, so you can still replay any moment from the Playback timeline.
			Events still in progress are not deleted.</p>
		<label class="check"><input type="checkbox" id="del-kept"> Also delete events marked <b>Keep</b></label>
		<p class="msg err" id="del-msg"></p>
		<div class="btns" style="margin-top: 0.8rem">
			<span class="spacer"></span>
			<button class="btn" type="button" data-act="cancel">Cancel</button>
			<button class="btn danger" type="button" data-act="delete">Delete all events</button>
		</div>`;
	document.body.appendChild(dialog);
	dialog.addEventListener("close", () => dialog.remove());
	dialog.addEventListener("click", async (e) => {
		const act = e.target.dataset.act;
		if (act === "cancel") return dialog.close();
		if (act !== "delete") return;
		e.target.disabled = true;
		const includeKept = dialog.querySelector("#del-kept").checked;
		try {
			const r = await PQ.api("/api/events/delete-all", { method: "POST", body: { confirmed: true, include_kept: includeKept } });
			dialog.close();
			const kept = r.remaining ? ` (${r.remaining} kept or in progress)` : "";
			PQ.toast(`${r.deleted} event${r.deleted === 1 ? "" : "s"} deleted${kept}`);
			document.dispatchEvent(new CustomEvent("pq:events-deleted", { detail: r }));
		} catch (err) {
			dialog.querySelector("#del-msg").textContent = err.message;
			e.target.disabled = false;
		}
	});
	dialog.showModal();
};

// ---------------------------------------------------------------- formatting (always Pi local time)
// Times from the server are epoch seconds (UTC). To show them in the Pi's local time
// whatever timezone the browser is in, add the Pi's UTC offset (PQ.tzOffset, seconds)
// and then read the date with the getUTC...() methods, which ignore the browser's zone.
const piDate = (t) => new Date((t + PQ.tzOffset) * 1000);
const pad = (n, w = 2) => String(n).padStart(w, "0");
/** "HH:MM:SS" (or "HH:MM:SS.mmm" with ms) in Pi time; "--" for no value. */
PQ.fmtTime = (t, ms = false) => {
	if (t == null) return "--";
	const d = piDate(t);
	return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}` + (ms ? "." + pad(d.getUTCMilliseconds(), 3) : "");
};
/** "YYYY-MM-DD" in Pi time (the same form as the Playback date box and /api/day). */
PQ.fmtDate = (t) => { const d = piDate(t); return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`; };
PQ.fmtDateTime = (t, ms) => `${PQ.fmtDate(t)} ${PQ.fmtTime(t, ms)}`;
/** Event length as ms, s or "min s". No length (null) means the event hasn't ended. */
PQ.fmtDuration = (s) => {
	if (s == null) return "ongoing";
	if (s < 1) return `${Math.round(s * 1000)} ms`;
	if (s < 60) return `${s.toFixed(s < 10 ? 2 : 1)} s`;
	return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
};
/** Number with fixed decimals and a unit, or "--" if missing (the server sends NaN as null). */
PQ.num = (v, digits = 1, unit = "") => (v == null || !isFinite(v) ? "--" : v.toFixed(digits) + unit);
/** Escape text before putting it into innerHTML, so it shows as text and not as markup. */
PQ.esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

/** One-line description of an event's worst value. */
PQ.worst = (e) => {
	if (e.kind === "NG_HIGH") return `${PQ.num(e.worst_v, 1)} V N-G`;
	if (e.kind === "SPIKE") return `${PQ.num(e.worst_v, 0)} V peak (${PQ.num(e.max_pct, 0)}%)`;
	if (e.kind === "SWELL") return `${PQ.num(e.max_pct, 1)}% · ${PQ.num(e.worst_v, 1)} V`;
	// DISTORTION: max_pct = worst cycle-to-cycle shape change, thd_pct = worst THD
	if (e.kind === "DISTORTION") return `THD ${PQ.num(e.thd_pct, 1)}% · shape change ${PQ.num(e.max_pct, 1)}%`;
	return `${PQ.num(e.min_pct, 1)}% · ${PQ.num(e.worst_v, 1)} V`;
};

// ---------------------------------------------------------------- header
/** Fill the header clock and highlight the current nav link. */
PQ.header = function () {
	const here = location.pathname.replace(/\/$/, "") || "/";
	document.querySelectorAll(".nav a").forEach((a) => a.classList.toggle("on", a.getAttribute("href") === here));
	const clock = document.getElementById("clock");
	// The Pi's clock (this computer's clock + the measured difference, so no request each
	// time), in Pi local time, updated twice a second.
	if (clock) setInterval(() => { clock.textContent = PQ.fmtTime(PQ.piNow()); }, 500);
};

// ---------------------------------------------------------------- Pi clock check
// Every recording and event is stamped with the Pi's clock. Without internet the Pi can't
// sync it, and a Pi without a charged RTC battery restarts with an old time, so its
// recordings get filed under the wrong day. Each /api/live or /api/system reply carries
// the Pi's time ("now"); if it differs from this computer's by more than CLOCK_WARN_S,
// a red bar under the header says so and offers to set the Pi to this computer's time.
const CLOCK_WARN_S = 120;
PQ.clockSkew = 0;                       // Pi clock minus this computer's clock, seconds
/** The Pi's current time (epoch s), estimated without asking the Pi. */
PQ.piNow = () => Date.now() / 1000 + PQ.clockSkew;

/** Record the Pi's time from a reply (piTime) against this computer's time at the
    middle of the request (localTime), and show or hide the warning bar. */
PQ.noteClock = function (piTime, localTime) {
	PQ.clockSkew = piTime - localTime;
	let bar = document.getElementById("clock-warn");
	if (Math.abs(PQ.clockSkew) <= CLOCK_WARN_S) {
		if (bar) bar.hidden = true;
		return;
	}
	if (!bar) {
		bar = document.createElement("div");
		bar.id = "clock-warn";
		bar.className = "clock-warn";
		bar.innerHTML = `<span class="text"></span>
			<button class="btn sm" type="button">Set the Pi's clock to this computer's time</button>`;
		bar.querySelector("button").onclick = setPiClock;
		const top = document.querySelector(".topbar");
		if (top) top.after(bar); else document.body.prepend(bar);
	}
	bar.hidden = false;
	bar.querySelector(".text").textContent = `⚠ The Pi's clock is ${fmtSpan(Math.abs(PQ.clockSkew))} `
		+ `${PQ.clockSkew < 0 ? "behind" : "ahead of"} this computer (Pi: ${PQ.fmtDateTime(PQ.piNow())}). `
		+ "New recordings and events are stamped with the Pi's time, so they appear under that date.";
};

/** Length of time as "3 d 23 h", "5 h 12 min" or "7 min". */
function fmtSpan(s) {
	const min = Math.round(s / 60);       // whole minutes first, so 3 d 22 h 59.9 min reads 3 d 23 h
	const d = Math.floor(min / 1440), h = Math.floor((min % 1440) / 60), m = min % 60;
	return d ? `${d} d ${h} h` : h ? `${h} h ${m} min` : `${m} min`;
}

/** Warning bar button: after a confirm, POST /api/clock/manual with this computer's
    time written in the Pi's local time (the same request as Settings -> Set manually). */
async function setPiClock() {
	const now = Date.now() / 1000;
	const local = `${PQ.fmtDate(now)}T${PQ.fmtTime(now)}`;
	if (!confirm(`Set the Pi's clock to ${local.replace("T", " ")} (this computer's time)?\n\n`
		+ "Recording carries on; from then on it is stamped with the new time. "
		+ "What was already recorded keeps the time it was stamped with.")) return;
	try {
		await PQ.api("/api/clock/manual", { method: "POST", body: { confirmed: true, local_datetime: local } });
		PQ.toast("Setting the Pi's clock... the bar goes away once it's done");
	} catch (err) {
		PQ.toast(err.message, false);
	}
}

/** Status pills from a /api/live reply (the Settings page passes the "live" part of
    /api/system, which has the same fields except storage_error). */
PQ.renderPills = function (el, live) {
	if (!el) return;
	const pills = [];
	if (live.error) pills.push(`<span class="pill bad" title="${PQ.esc(live.error)}"><span class="dot"></span>ADC Error</span>`);
	else if (live.v_ln == null) pills.push('<span class="pill warn"><span class="dot"></span>Waiting for data</span>');
	else pills.push('<span class="pill ok"><span class="dot"></span>Monitoring</span>');
	if (live.recording) pills.push(`<span class="pill bad rec"><span class="dot"></span>REC ${Math.round(live.continuous_rate)}/s</span>`);
	if (live.capturing) pills.push('<span class="pill warn">Capturing event</span>');
	if (live.storage_error) pills.push(`<span class="pill bad" title="${PQ.esc(live.storage_error)}">Storage error</span>`);
	// missed-sample count is shown only on the Settings page (System card)
	el.innerHTML = pills.join("");
};

document.addEventListener("DOMContentLoaded", () => PQ.header());

/* Shared helpers for every page: API calls, Pi-local time formatting, header. */
"use strict";

const PQ = (window.PQ = window.PQ || {});

PQ.KIND_LABEL = { SAG: "Sag", SWELL: "Swell", INTERRUPTION: "Interruption", SPIKE: "Spike", NG_HIGH: "Neutral-Ground High" };
PQ.KIND_ORDER = ["SAG", "SWELL", "INTERRUPTION", "SPIKE", "NG_HIGH"];
PQ.tzOffset = -new Date().getTimezoneOffset() * 60;   // replaced by the Pi's offset from /api/live

// ---------------------------------------------------------------- API
let tokenPromise = null;
PQ.token = () => (tokenPromise ||= fetch("/api/session", { cache: "no-store" }).then((r) => r.json()).then((d) => d.token));

const inFlight = new Set();             // polling requests still waiting for the Pi (see wake-up below)
let pollStarting = false;               // true while a poller is starting its request

PQ.api = async function (path, { method = "GET", body, timeout = 10000 } = {}) {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), timeout);
	if (pollStarting) inFlight.add(controller);   // only background polls; never a load or save the user started
	try {
		const headers = {};
		if (method !== "GET") {
			headers["X-Dashboard-Token"] = await PQ.token();
			headers["Content-Type"] = "application/json";
		}
		const response = await fetch(path, {
			method, headers, cache: "no-store", signal: controller.signal,
			body: body === undefined ? undefined : JSON.stringify(body),
		});
		const data = await response.json().catch(() => ({}));
		if (!response.ok) throw new Error(data.error || "HTTP " + response.status);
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

/** Run fn now and then every ms, waiting for each run to finish (no pile-up).
    While the tab is hidden it slows to every 5 s; when it's shown again it runs at once. */
const pollers = new Set();
PQ.poll = function (fn, ms) {
	const p = { timer: null, running: false, again: false, stopped: false };
	const tick = async () => {
		clearTimeout(p.timer);
		if (p.stopped || p.running) return;
		p.running = true;
		try {
			pollStarting = true;
			const run = fn();                   // fn's first PQ.api call starts in here, so it gets marked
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
let lastWake = 0;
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

/** Trigger a file download from a same-origin URL (keeps the page). */
PQ.download = function (url) {
	const link = document.createElement("a");
	link.href = url;
	link.download = "";
	document.body.appendChild(link);
	link.click();
	link.remove();
};

/** Short message that pops up at the top of the page and fades away. */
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
    Pages listen for the "pq:events-deleted" event to refresh their lists. */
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
const piDate = (t) => new Date((t + PQ.tzOffset) * 1000);
const pad = (n, w = 2) => String(n).padStart(w, "0");
PQ.fmtTime = (t, ms = false) => {
	if (t == null) return "--";
	const d = piDate(t);
	return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}` + (ms ? "." + pad(d.getUTCMilliseconds(), 3) : "");
};
PQ.fmtDate = (t) => { const d = piDate(t); return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`; };
PQ.fmtDateTime = (t, ms) => `${PQ.fmtDate(t)} ${PQ.fmtTime(t, ms)}`;
PQ.fmtDuration = (s) => {
	if (s == null) return "ongoing";
	if (s < 1) return `${Math.round(s * 1000)} ms`;
	if (s < 60) return `${s.toFixed(s < 10 ? 2 : 1)} s`;
	return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
};
PQ.num = (v, digits = 1, unit = "") => (v == null || !isFinite(v) ? "--" : v.toFixed(digits) + unit);
PQ.esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

/** One-line description of an event's worst value. */
PQ.worst = (e) => {
	if (e.kind === "NG_HIGH") return `${PQ.num(e.worst_v, 1)} V N-G`;
	if (e.kind === "SPIKE") return `${PQ.num(e.worst_v, 0)} V peak (${PQ.num(e.max_pct, 0)}%)`;
	if (e.kind === "SWELL") return `${PQ.num(e.max_pct, 1)}% · ${PQ.num(e.worst_v, 1)} V`;
	return `${PQ.num(e.min_pct, 1)}% · ${PQ.num(e.worst_v, 1)} V`;
};

// ---------------------------------------------------------------- header
/** Fill the header clock and highlight the current nav link. */
PQ.header = function () {
	const here = location.pathname.replace(/\/$/, "") || "/";
	document.querySelectorAll(".nav a").forEach((a) => a.classList.toggle("on", a.getAttribute("href") === here));
	const clock = document.getElementById("clock");
	if (clock) setInterval(() => { clock.textContent = PQ.fmtTime(Date.now() / 1000); }, 500);
};

/** Status pills from a /api/live reply. */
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

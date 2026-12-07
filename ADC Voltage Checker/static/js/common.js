/* Shared helpers for every page: API calls, Pi-local time formatting, header. */
"use strict";

const PQ = (window.PQ = window.PQ || {});

PQ.KIND_LABEL = { SAG: "Sag", SWELL: "Swell", INTERRUPTION: "Interruption", SPIKE: "Spike", NG_HIGH: "Neutral-Ground High" };
PQ.KIND_ORDER = ["SAG", "SWELL", "INTERRUPTION", "SPIKE", "NG_HIGH"];
PQ.tzOffset = -new Date().getTimezoneOffset() * 60;   // replaced by the Pi's offset from /api/live

// ---------------------------------------------------------------- API
let tokenPromise = null;
PQ.token = () => (tokenPromise ||= fetch("/api/session", { cache: "no-store" }).then((r) => r.json()).then((d) => d.token));

PQ.api = async function (path, { method = "GET", body, timeout = 10000 } = {}) {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), timeout);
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
		if (err.name === "AbortError") throw new Error("The Pi didn't answer in time.");
		throw err;
	} finally {
		clearTimeout(timer);
	}
};

/** Run fn now and then every ms, waiting for each run to finish (no pile-up). */
PQ.poll = function (fn, ms) {
	let stopped = false;
	const tick = async () => {
		if (stopped) return;
		try { await fn(); } catch (err) { console.warn(err); }
		if (!stopped) setTimeout(tick, document.hidden ? Math.max(ms, 2000) : ms);
	};
	tick();
	return () => { stopped = true; };
};

/** Trigger a file download from a same-origin URL (keeps the page). */
PQ.download = function (url) {
	const link = document.createElement("a");
	link.href = url;
	link.download = "";
	document.body.appendChild(link);
	link.click();
	link.remove();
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

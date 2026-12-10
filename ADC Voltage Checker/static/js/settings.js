/* Settings page: calibration, limits, storage, Pi clock, system info and log.
   Each settings box in settings.html has data-setting="<name>", the key of that value
   in the server's settings (GET/POST /api/settings, stored in data/settings.json).
   There is no Save button: each box saves itself (see "automatic save" below). */
"use strict";

(function () {
	const PQ = window.PQ;
	const $ = (id) => document.getElementById(id);
	const inputs = () => [...document.querySelectorAll("[data-setting]")];
	let saved = {};                     // last values the Pi confirmed

	// ---------------------------------------------------------------- loading settings
	/** Show a green (ok) or red message in the <p class="msg"> with this id. */
	function message(id, text, ok = true) {
		$(id).className = "msg " + (ok ? "ok" : "err");
		$(id).textContent = text;
	}

	/** A setting as shown in a box or message: numbers with at most 4 decimals. */
	const show = (v) => (typeof v === "number" ? +v.toFixed(4) : v ?? "");

	/** Put the server's settings into every data-setting box and remember them as "saved". */
	function fill(settings) {
		saved = settings;
		for (const input of inputs()) {
			if (input === document.activeElement && input.dataset.editing) continue;   // don't overwrite what's being typed
			input.value = show(settings[input.dataset.setting]);
		}
		$("site-name").textContent = settings.site_name;
	}

	/** Load all settings once at page start: GET /api/settings. */
	async function loadSettings() {
		fill((await PQ.api("/api/settings")).settings);
	}

	// ---------------------------------------------------------------- automatic save
	// Each box saves on its own when you leave it or press Enter ("change"), not on
	// every keystroke, so half-typed numbers (e.g. "1" on the way to "120") are never applied.
	// Only the changed setting is sent (POST /api/settings { name: value }). The server
	// checks it and replies with all the settings, which are shown again. If it refuses
	// the value (e.g. out of range), the box goes back to the last saved value and a red
	// message gives the server's reason. An emptied number box is sent as "" so the
	// server rejects it with a message, rather than saving 0.
	// While a box is being typed in it is marked data-editing, so a fill() from another
	// box's save doesn't overwrite it.
	/** The label text in front of a box, for the pop-up messages. */
	const labelOf = (input) => input.closest("label")?.firstChild?.textContent.trim() || input.dataset.setting;

	document.addEventListener("input", (e) => { if (e.target.dataset?.setting) e.target.dataset.editing = "1"; });
	document.addEventListener("change", async (e) => {
		const input = e.target;
		const name = input.dataset?.setting;
		if (!name) return;
		delete input.dataset.editing;
		const value = input.type === "number" ? (input.value.trim() === "" ? NaN : Number(input.value)) : input.value;
		if (value === saved[name]) return;                 // nothing changed, nothing to save
		try {
			const result = await PQ.api("/api/settings", { method: "POST", body: { [name]: Number.isNaN(value) ? "" : value } });
			fill(result.settings);
			PQ.toast(`Settings saved automatically · ${labelOf(input)}: ${show(result.settings[name])}`);
		} catch (err) {
			input.value = show(saved[name]);
			PQ.toast(`Not saved · ${labelOf(input)}: ${err.message} (kept ${input.value})`, false);
		}
	});
	document.addEventListener("keydown", (e) => {
		if (e.key === "Enter" && e.target.dataset?.setting) e.target.blur();   // Enter = done with this box
	});

	// ---------------------------------------------------------------- calibration and nominal buttons
	// Calibrate: POST /api/calibrate { actual_v }. The server averages 2 s of the live
	// L-N RMS and scales both channel ratios by true / measured, then saves them.
	$("cal-btn").onclick = async () => {
		const actual = Number($("cal-actual").value);
		if (!actual) return message("cal-msg", "Enter the true Line-Neutral voltage first.", false);
		if (!confirm(`Scale both channel ratios so the current reading becomes ${actual} V?`)) return;
		try {
			const result = await PQ.api("/api/calibrate", { method: "POST", body: { actual_v: actual } });
			fill(result.settings);
			message("cal-msg", result.message);
			PQ.toast("Settings saved automatically · new channel ratios");
		} catch (err) {
			message("cal-msg", err.message, false);
		}
	};

	// Use current reading as nominal: POST /api/nominal-from-current (2 s average of L-N RMS, saved as nominal_v).
	$("nominal-btn").onclick = async () => {
		try {
			const result = await PQ.api("/api/nominal-from-current", { method: "POST", body: {} });
			fill(result.settings);
			message("nominal-msg", result.message);
			PQ.toast(`Settings saved automatically · Nominal voltage (V): ${show(result.settings.nominal_v)}`);
		} catch (err) {
			message("nominal-msg", err.message, false);
		}
	};

	// ---------------------------------------------------------------- live status, storage, system
	const gb = (b) => (b / 1e9).toFixed(1) + " GB";
	/** One "name ........ value" line (app.css .kv). */
	const kv = (k, v) => `<div class="kv"><span>${k}</span><b>${v}</b></div>`;

	/** Polled every 2 s: GET /api/system. Fills the header pills, the "Measured now"
	    lines in Calibration, the Storage and System lists, and the Pi Date & Time card. */
	async function refreshSystem() {
		const s = await PQ.api("/api/system");
		const live = s.live;
		PQ.tzOffset = s.tz_offset_s;
		showClock(s.now, s.network);
		PQ.renderPills($("pills"), live);
		$("cal-now").textContent = PQ.num(live.v_ln, 2, " V");
		$("cal-lgng").textContent = `${PQ.num(live.v_lg, 2, " V")} / ${PQ.num(live.v_ng, 2, " V")}`;
		const st = s.storage;
		$("storage-stats").innerHTML =
			kv("Database size", gb(st.db_bytes)) +
			kv("Continuous recording", `${st.recorded_hours.toFixed(1)} h` + (st.oldest ? ` (since ${PQ.fmtDateTime(st.oldest)})` : "")) +
			kv("Events / kept / clips", `${st.events} / ${st.kept} / ${st.clips}`) +
			kv("Disk free", `${gb(st.disk_free)} of ${gb(st.disk_total)}`) +
			(st.dropped ? kv("Dropped writes", st.dropped) : "") +
			(st.error ? kv("Storage error", PQ.esc(st.error)) : "");
		const src = live.source || {};
		$("system-stats").innerHTML =
			kv("Sample reader", PQ.esc(src.name || "--")) +
			kv("Sample rate (measured)", `${live.rate.toFixed(1)} /s`) +
			kv("Continuous recording rate", `${live.continuous_rate.toFixed(1)} /s`) +
			(src.spi_hz ? kv("SPI clock", `${src.spi_hz / 1e6} MHz`) : "") +
			kv("Samples read", (src.samples || 0).toLocaleString()) +
			kv("Missed samples (estimated)", (src.missed || 0).toLocaleString()) +
			kv("Running for", PQ.fmtDuration(live.uptime_s)) +
			(live.error ? kv("Error", PQ.esc(live.error)) : "");
	}

	/** Pi Date & Time card: the Pi's time and its clock/NTP status (from /api/system).
	    The sync and manual buttons are disabled while the Pi is busy with a clock request. */
	function showClock(now, n) {
		$("pi-time").textContent = PQ.fmtDateTime(now);
		$("pi-mode").textContent = n.manual_time_mode === true ? "Manual (NTP off)" : n.manual_time_mode === false ? "Automatic NTP" : "Unknown";
		$("pi-net").textContent = n.internet_connected === true ? "Connected" : n.internet_connected === false ? "Not reachable" : "Not checked";
		$("pi-sync").textContent = n.last_sync || "not this run";
		message("net-msg", n.message || "", !n.error);
		$("sync-btn").disabled = n.busy;
		$("manual-btn").disabled = n.busy;
	}

	// ---------------------------------------------------------------- Pi clock actions
	// Both change the Pi's system clock, so both ask first and send confirmed: true
	// (the server refuses without it). The server only queues the request (HTTP 202);
	// the result shows up in showClock()'s message on a later poll.

	// Sync: POST /api/clock/sync (turns NTP back on and checks the internet).
	$("sync-btn").onclick = async () => {
		if (!confirm("Re-enable automatic NTP and request a fresh internet time sync?")) return;
		try {
			const r = await PQ.api("/api/clock/sync", { method: "POST", body: { confirmed: true } });
			message("net-msg", r.message);
		} catch (err) {
			message("net-msg", err.message, false);
		}
	};
	// Manual: open #manual-dialog pre-filled with the current Pi time, then
	// POST /api/clock/manual { local_datetime: "YYYY-MM-DDTHH:MM:SS" } in Pi local time.
	$("manual-btn").onclick = () => {
		$("manual-input").value = PQ.fmtDate(Date.now() / 1000) + "T" + PQ.fmtTime(Date.now() / 1000);
		$("manual-msg").textContent = "";
		$("manual-dialog").showModal();
	};
	$("manual-cancel").onclick = () => $("manual-dialog").close();
	$("manual-apply").onclick = async () => {
		let value = $("manual-input").value;
		if (value.length === 16) value += ":00";       // the browser leaves off ":SS" when seconds are 00
		if (!value) return;
		if (!confirm(`Set the Pi clock to ${value.replace("T", " ")} (Pi local time)? NTP stays off until you sync.`)) return;
		try {
			const r = await PQ.api("/api/clock/manual", { method: "POST", body: { local_datetime: value, confirmed: true } });
			$("manual-dialog").close();
			message("net-msg", r.message);
		} catch (err) {
			$("manual-msg").textContent = err.message;
		}
	};

	// ---------------------------------------------------------------- log
	/** Polled every 5 s: GET /api/logs (the last 80 lines). Stays scrolled to the
	    bottom if it was already there, but doesn't jump if you scrolled up to read. */
	async function refreshLog() {
		const { logs } = await PQ.api("/api/logs");
		const box = $("log-box");
		const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 20;
		box.textContent = logs.length ? logs.join("\n") : "Log is empty.";
		if (atBottom) box.scrollTop = box.scrollHeight;
	}
	// Export: download /api/logs/export as .txt or .csv. Delete all events: see common.js.
	$("log-export").onclick = () => PQ.download(`/api/logs/export?format=${$("log-format").value}`);
	$("delete-events").onclick = () => PQ.deleteAllEvents();
	document.addEventListener("pq:events-deleted", () => { refreshSystem().catch(console.warn); refreshLog().catch(console.warn); });

	// Clear log: POST /api/logs/clear { confirmed: true }. Only the log files; events stay.
	$("log-clear").onclick = async () => {
		if (!confirm("Permanently clear ALL log files on the Pi? Recorded events and waveforms are not affected. Export first if needed.")) return;
		try {
			const r = await PQ.api("/api/logs/clear", { method: "POST", body: { confirmed: true } });
			message("log-msg", r.message);
			refreshLog();
		} catch (err) {
			message("log-msg", err.message, false);
		}
	};

	// ---------------------------------------------------------------- start
	// Settings are loaded once; the status/clock and log keep refreshing (PQ.poll, common.js).
	loadSettings().catch((err) => PQ.toast("Could not load settings: " + err.message, false));
	PQ.poll(refreshSystem, 2000);
	PQ.poll(refreshLog, 5000);
})();

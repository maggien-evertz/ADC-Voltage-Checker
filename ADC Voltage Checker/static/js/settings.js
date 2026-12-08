/* Settings page: calibration, limits, storage, Pi clock, system info and log. */
"use strict";

(function () {
	const PQ = window.PQ;
	const $ = (id) => document.getElementById(id);
	const inputs = () => [...document.querySelectorAll("[data-setting]")];
	let saved = {};                     // last values the Pi confirmed

	function message(id, text, ok = true) {
		$(id).className = "msg " + (ok ? "ok" : "err");
		$(id).textContent = text;
	}

	function fill(settings) {
		saved = settings;
		for (const input of inputs()) {
			if (input === document.activeElement && input.dataset.editing) continue;   // don't overwrite what's being typed
			const value = settings[input.dataset.setting];
			input.value = typeof value === "number" ? +value.toFixed(4) : value ?? "";
		}
		$("site-name").textContent = settings.site_name;
	}

	async function loadSettings() {
		fill((await PQ.api("/api/settings")).settings);
	}

	// ---------------------------------------------------------------- automatic save
	// Each box saves on its own when you leave it or press Enter ("change"), not on
	// every keystroke, so half-typed numbers (e.g. "1" on the way to "120") are never applied.
	const labelOf = (input) => input.closest("label")?.firstChild?.textContent.trim() || input.dataset.setting;

	document.addEventListener("input", (e) => { if (e.target.dataset?.setting) e.target.dataset.editing = "1"; });
	document.addEventListener("change", async (e) => {
		const input = e.target;
		const name = input.dataset?.setting;
		if (!name) return;
		delete input.dataset.editing;
		const value = input.type === "number" ? (input.value.trim() === "" ? NaN : Number(input.value)) : input.value;
		if (value === saved[name]) return;
		try {
			const result = await PQ.api("/api/settings", { method: "POST", body: { [name]: Number.isNaN(value) ? "" : value } });
			fill(result.settings);
			const shown = typeof result.settings[name] === "number" ? +result.settings[name].toFixed(4) : result.settings[name];
			PQ.toast(`Settings saved automatically · ${labelOf(input)}: ${shown}`);
		} catch (err) {
			const old = saved[name];
			input.value = typeof old === "number" ? +old.toFixed(4) : old ?? "";
			PQ.toast(`Not saved · ${labelOf(input)}: ${err.message} (kept ${input.value})`, false);
		}
	});
	document.addEventListener("keydown", (e) => {
		if (e.key === "Enter" && e.target.dataset?.setting) e.target.blur();   // Enter = done with this box
	});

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

	$("nominal-btn").onclick = async () => {
		try {
			const result = await PQ.api("/api/nominal-from-current", { method: "POST", body: {} });
			fill(result.settings);
			message("nominal-msg", result.message);
			PQ.toast(`Settings saved automatically · Nominal voltage (V): ${+result.settings.nominal_v.toFixed(4)}`);
		} catch (err) {
			message("nominal-msg", err.message, false);
		}
	};

	// ---------------------------------------------------------------- live status, storage, system
	const gb = (b) => (b / 1e9).toFixed(1) + " GB";
	const kv = (k, v) => `<div class="kv"><span>${k}</span><b>${v}</b></div>`;

	async function refreshSystem() {
		const s = await PQ.api("/api/system");
		const live = s.live;
		PQ.tzOffset = s.tz_offset_s;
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

	async function refreshClock() {
		const live = await PQ.api("/api/live");
		const n = live.network;
		$("pi-time").textContent = PQ.fmtDateTime(live.now);
		$("pi-mode").textContent = n.manual_time_mode === true ? "Manual (NTP off)" : n.manual_time_mode === false ? "Automatic NTP" : "Unknown";
		$("pi-net").textContent = n.internet_connected === true ? "Connected" : n.internet_connected === false ? "Not reachable" : "Not checked";
		$("pi-sync").textContent = n.last_sync || "not this run";
		message("net-msg", n.message || "", !n.error);
		$("sync-btn").disabled = n.busy;
		$("manual-btn").disabled = n.busy;
	}

	// ---------------------------------------------------------------- Pi clock actions
	$("sync-btn").onclick = async () => {
		if (!confirm("Re-enable automatic NTP and request a fresh internet time sync?")) return;
		try {
			const r = await PQ.api("/api/clock/sync", { method: "POST", body: { confirmed: true } });
			message("net-msg", r.message);
		} catch (err) {
			message("net-msg", err.message, false);
		}
	};
	$("manual-btn").onclick = () => {
		$("manual-input").value = PQ.fmtDate(Date.now() / 1000) + "T" + PQ.fmtTime(Date.now() / 1000);
		$("manual-msg").textContent = "";
		$("manual-dialog").showModal();
	};
	$("manual-cancel").onclick = () => $("manual-dialog").close();
	$("manual-apply").onclick = async () => {
		let value = $("manual-input").value;
		if (value.length === 16) value += ":00";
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
	async function refreshLog() {
		const { logs } = await PQ.api("/api/logs");
		const box = $("log-box");
		const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 20;
		box.textContent = logs.length ? logs.join("\n") : "Log is empty.";
		if (atBottom) box.scrollTop = box.scrollHeight;
	}
	$("log-export").onclick = () => PQ.download(`/api/logs/export?format=${$("log-format").value}`);
	$("delete-events").onclick = () => PQ.deleteAllEvents();
	document.addEventListener("pq:events-deleted", () => { refreshSystem().catch(console.warn); refreshLog().catch(console.warn); });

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

	loadSettings().catch((err) => PQ.toast("Could not load settings: " + err.message, false));
	PQ.poll(refreshSystem, 2000);
	PQ.poll(refreshClock, 2000);
	PQ.poll(refreshLog, 5000);
})();

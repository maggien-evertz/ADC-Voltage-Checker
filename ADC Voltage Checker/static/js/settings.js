/* Settings page: calibration, limits, storage, Pi clock, system info and log. */
"use strict";

(function () {
	const PQ = window.PQ;
	const $ = (id) => document.getElementById(id);
	const inputs = () => [...document.querySelectorAll("[data-setting]")];
	let dirty = false;

	function message(id, text, ok = true) {
		$(id).className = "msg " + (ok ? "ok" : "err");
		$(id).textContent = text;
	}

	function fill(settings) {
		for (const input of inputs()) {
			const value = settings[input.dataset.setting];
			input.value = typeof value === "number" ? +value.toFixed(4) : value ?? "";
		}
		$("site-name").textContent = settings.site_name;
		dirty = false;
	}
	document.addEventListener("input", (e) => { if (e.target.dataset?.setting) dirty = true; });

	async function loadSettings() {
		fill((await PQ.api("/api/settings")).settings);
	}

	// ---------------------------------------------------------------- save / calibrate
	$("save-btn").onclick = async () => {
		const body = {};
		for (const input of inputs()) body[input.dataset.setting] = input.type === "number" ? Number(input.value) : input.value;
		try {
			const result = await PQ.api("/api/settings", { method: "POST", body });
			fill(result.settings);
			message("save-msg", result.message);
		} catch (err) {
			message("save-msg", err.message, false);
		}
	};

	$("cal-btn").onclick = async () => {
		const actual = Number($("cal-actual").value);
		if (!actual) return message("cal-msg", "Enter the true Line-Neutral voltage first.", false);
		if (!confirm(`Scale both channel ratios so the current reading becomes ${actual} V?`)) return;
		try {
			const result = await PQ.api("/api/calibrate", { method: "POST", body: { actual_v: actual } });
			fill(result.settings);
			message("cal-msg", result.message);
		} catch (err) {
			message("cal-msg", err.message, false);
		}
	};

	$("nominal-btn").onclick = async () => {
		try {
			const result = await PQ.api("/api/nominal-from-current", { method: "POST", body: {} });
			fill(result.settings);
			message("nominal-msg", result.message);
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

	window.addEventListener("beforeunload", (e) => { if (dirty) e.preventDefault(); });

	loadSettings().catch((err) => message("save-msg", "Could not load settings: " + err.message, false));
	PQ.poll(refreshSystem, 2000);
	PQ.poll(refreshClock, 2000);
	PQ.poll(refreshLog, 5000);
})();

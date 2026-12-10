/* Playback page: day timeline, event list and the waveform player.
   The player plays one of two things:
     - an event: its full-rate clip (/api/events/<id>/clip), 2 s before to 2 s after;
     - a "range": 2 minutes of the continuous recording (/api/range), opened by
       clicking the timeline. Reaching the end of a range loads the next 2 minutes.
   The whole loaded waveform is kept in the browser, so playing, scrubbing and
   stepping need no further requests to the Pi.
   This page does not poll; it loads data only when you pick a day, event or moment. */
"use strict";

(function () {
	const PQ = window.PQ;
	const $ = (id) => document.getElementById(id);
	const RANGE_SECONDS = 120;          // continuous recording is loaded 2 minutes at a time
	// Defaults until init() gets the real settings from /api/live.
	let cfg = { nominal_v: 120, nominal_hz: 60, sag_pct: 90, swell_pct: 110, spike_pct: 120 };
	let dayEvents = [];                 // events of the day shown on the timeline / in the table
	let player = null;                  // loaded data, see show() (null = nothing loaded)
	let playhead = 0;                   // current position, epoch seconds
	let playing = false;

	// ============================================================== day timeline
	// One day of L-N RMS (min/max per minute) from /api/day, with a coloured line at
	// each event and a white dashed line at the playhead. Clicking loads 2 minutes of
	// the continuous recording, starting 10 s before the click, with the playhead at the click.
	const dayChart = PQ.chart($("day-chart"), {
		time: true, yLabel: "V RMS",
		series: [{ label: "Max", color: PQ.color("--series-ln"), width: 1 }, { label: "Min", color: PQ.color("--series-ln"), width: 1 }],
		bands: [[1, 2]],
		yRange: (u, min, max) => [Math.max(0, Math.min(min ?? cfg.nominal_v, cfg.nominal_v * 0.85)), Math.max(max ?? cfg.nominal_v, cfg.nominal_v * 1.15)],
		hlines: () => [
			{ y: cfg.nominal_v * cfg.swell_pct / 100, color: PQ.color("--swell") },
			{ y: cfg.nominal_v * cfg.sag_pct / 100, color: PQ.color("--sag") },
		],
		vlines: () => [
			...dayEvents.map((e) => ({ x: PQ.toChartTime(e.t_start), color: kindColor(e.kind), width: 2 })),
			...(player ? [{ x: PQ.toChartTime(playhead), color: "#fff", width: 1, dash: [3, 3] }] : []),
		],
		onClick: (x) => {
			const t = PQ.fromChartTime(x);
			loadRange(t - 10, t - 10 + RANGE_SECONDS, t);
		},
	});

	/** Event type -> its colour from app.css. */
	function kindColor(kind) { return PQ.color(PQ.KIND_COLOR[kind] || "--muted"); }

	/** Load one day ("YYYY-MM-DD", Pi local date) into the timeline and the event table.
	    /api/day returns per-minute buckets [t, rms_min, rms_max, freq_avg, ng_max] and the
	    day's events. The x axis is pinned to midnight-to-midnight so a partly recorded
	    day still shows the whole day. */
	async function loadDay(date) {
		$("day").value = date;
		$("day-msg").textContent = "Loading...";
		try {
			const data = await PQ.api(`/api/day?date=${date}`, { timeout: 30000 });
			dayEvents = data.events;
			const b = data.buckets;
			dayChart.setData([b.map((r) => PQ.toChartTime(r[0])), b.map((r) => r[2]), b.map((r) => r[1])], false);
			dayChart.setScale("x", { min: PQ.toChartTime(data.t0), max: PQ.toChartTime(data.t1) });
			$("day-msg").textContent = b.length ? `${(b.length / 60).toFixed(1)} h recorded this day · ${dayEvents.length} events`
				: "No continuous recording for this day (older than the retention period, or the monitor wasn't running).";
			renderEvents();
		} catch (err) {
			$("day-msg").textContent = "Could not load the day: " + err.message;
		}
	}

	/** Previous / next day. Uses noon UTC so adding a day never lands on the wrong date. */
	function shiftDay(days) {
		const d = new Date($("day").value + "T12:00:00Z");
		d.setUTCDate(d.getUTCDate() + days);
		loadDay(d.toISOString().slice(0, 10));
	}
	$("day-prev").onclick = () => shiftDay(-1);
	$("day-next").onclick = () => shiftDay(1);
	$("day-today").onclick = () => loadDay(PQ.fmtDate(Date.now() / 1000));
	$("day").onchange = () => $("day").value && loadDay($("day").value);

	// ============================================================== event table
	/** Fill the Events table from dayEvents (no request), applying the type and "Kept only"
	    filters. The row playing in the player is highlighted (class "sel"). */
	function renderEvents() {
		const kind = $("ev-kind").value;
		const keptOnly = $("ev-kept").checked;
		const list = dayEvents.filter((e) => (!kind || e.kind === kind) && (!keptOnly || e.keep));
		$("ev-sub").textContent = `${$("day").value} · ${list.length} shown`;
		$("ev-rows").innerHTML = list.map((e) => `
			<tr data-id="${PQ.esc(e.id)}" class="${player?.event?.id === e.id ? "sel" : ""}">
				<td>${PQ.fmtTime(e.t_start, true)}</td>
				<td><span class="tag ${e.kind}">${PQ.esc(PQ.KIND_LABEL[e.kind] || e.kind)}</span></td>
				<td>${PQ.esc(PQ.worst(e))}</td>
				<td>${PQ.fmtDuration(e.duration_s)}</td>
				<td><input type="checkbox" data-keep ${e.keep ? "checked" : ""}></td>
				<td class="btns">
					<button class="btn sm" data-play>Play</button>
					<button class="btn sm" data-export="csv">Export CSV</button>
					<button class="btn sm" data-export="abw">Export ABW</button>
				</td>
			</tr>`).join("") || `<tr><td colspan="6" class="hint">No events.</td></tr>`;
	}
	$("ev-kind").onchange = renderEvents;
	$("ev-kept").onchange = renderEvents;
	$("ev-delete-all").onclick = () => PQ.deleteAllEvents();
	document.addEventListener("pq:events-deleted", async () => {
		await loadDay($("day").value);
		// the event in the player may be gone: close it (a timeline moment stays open)
		if (player?.mode === "event" && !dayEvents.some((x) => x.id === player.event.id)) {
			setPlaying(false);
			player = null;
			$("pb-title").textContent = "Player";
			$("pb-subtitle").textContent = "Choose an event below or click the timeline";
			$("pb-actions").innerHTML = "";
			$("pb-body").hidden = true;
			$("pb-empty").hidden = false;
			history.replaceState(null, "", "/playback");
			renderEvents();
			dayChart.redraw(false);
		}
	});
	// Row buttons, one listener for the whole table (rows are rebuilt often):
	//   Play       -> loadEvent()
	//   Export     -> download /api/events/<id>/export (always the worst cycle here)
	//   Keep box   -> POST /api/events/<id> { keep }; on error the tick is put back
	$("ev-rows").addEventListener("click", async (e) => {
		const row = e.target.closest("tr[data-id]");
		if (!row) return;
		const id = row.dataset.id;
		if (e.target.matches("[data-play]")) loadEvent(id);
		else if (e.target.matches("[data-export]")) {
			PQ.download(`/api/events/${encodeURIComponent(id)}/export?format=${e.target.dataset.export}`);
		}
		else if (e.target.matches("[data-keep]")) {
			try {
				await PQ.api(`/api/events/${encodeURIComponent(id)}`, { method: "POST", body: { keep: e.target.checked } });
				const ev = dayEvents.find((x) => x.id === id);
				if (ev) ev.keep = e.target.checked ? 1 : 0;
			} catch (err) {
				e.target.checked = !e.target.checked;
				alert(err.message);
			}
		}
	});

	// ============================================================== player charts
	// Waveform around the playhead. x = ms from the playhead (0 = the white dashed line).
	// The y range grows if the waveform goes beyond ±130% of the nominal peak.
	const scope = PQ.chart($("pb-scope"), {
		xLabel: "ms from playhead", yLabel: "Volts",
		series: PQ.waveSeries(),
		yRange: (u, min, max) => {
			const r = Math.max(cfg.nominal_v * Math.SQRT2 * 1.3, Math.abs(min ?? 0) * 1.05, Math.abs(max ?? 0) * 1.05);
			return [-r, r];
		},
		vlines: () => [{ x: 0, color: "#fff", width: 1, dash: [3, 3] }],
		hlines: () => PQ.spikeLines(cfg),
	});
	// Vertical lines on the RMS and frequency charts: the playhead (solid white) and,
	// for an event, its start and end (dashed, in the event's colour).
	const markers = () => {
		const lines = [{ x: PQ.toChartTime(playhead), color: "#fff", width: 1.5 }];
		if (player?.event) {
			const e = player.event;
			lines.push({ x: PQ.toChartTime(e.t_start), color: kindColor(e.kind), dash: [4, 3] });
			if (e.t_end) lines.push({ x: PQ.toChartTime(e.t_end), color: kindColor(e.kind), dash: [4, 3] });
		}
		return lines;
	};
	const seekFromChart = (x) => { seek(PQ.fromChartTime(x)); };   // click on RMS/frequency chart = jump there
	const rmsChart = PQ.chart($("pb-rms"), {
		time: true,
		series: [{ label: "Max", color: PQ.color("--series-ln"), width: 1.5 }, { label: "Min", color: PQ.color("--series-ln"), width: 1 }],
		bands: [[1, 2]],
		yRange: (u, min, max) => [Math.max(0, Math.min(min ?? cfg.nominal_v, cfg.nominal_v * cfg.sag_pct / 100 - 5)),
			Math.max(max ?? cfg.nominal_v, cfg.nominal_v * cfg.swell_pct / 100 + 5)],
		hlines: () => [
			{ y: cfg.nominal_v * cfg.swell_pct / 100, color: PQ.color("--swell") },
			{ y: cfg.nominal_v, color: "#6b7280", dash: [2, 4] },
			{ y: cfg.nominal_v * cfg.sag_pct / 100, color: PQ.color("--sag") },
		],
		vlines: markers, onClick: seekFromChart,
	});
	const freqChart = PQ.chart($("pb-freq"), {
		time: true,
		series: [{ label: "Hz", color: PQ.color("--series-freq"), width: 1.5 }],
		yRange: (u, min, max) => PQ.freqRange(cfg, min, max),
		vlines: markers, onClick: seekFromChart,
	});

	// ============================================================== loading
	// loadEvent() and loadRange() fetch their data, convert it to one common shape and
	// hand it to show(), so the player code below doesn't care which kind it is.
	// Times (t0, t, start, end) are epoch seconds. A segment is an unbroken run of
	// samples starting at t0; a range can have several if the recording had gaps.

	/** Put loaded data into the player: set the title, subtitle and action buttons,
	    draw the RMS/frequency charts over start..end and move the playhead to startAt.
	    Common shape: { mode, event?, segments:[{t0, rate, ln, lg, ng}], rms:{t,max,min}, freq:{t,v}, start, end } */
	function show(data, title, subtitle, actions, startAt) {
		player = data;
		$("pb-title").textContent = title;
		$("pb-subtitle").textContent = subtitle;
		$("pb-actions").innerHTML = actions;
		$("pb-body").hidden = false;
		$("pb-empty").hidden = true;
		$("pb-msg").textContent = "";
		const xt = data.rms.t.map(PQ.toChartTime);
		rmsChart.setData([xt, data.rms.max, data.rms.min]);
		freqChart.setData([data.freq.t.map(PQ.toChartTime), data.freq.v]);
		for (const u of [rmsChart, freqChart]) u.setScale("x", { min: PQ.toChartTime(data.start), max: PQ.toChartTime(data.end) });
		seek(startAt ?? data.start);              // seek() -> render() also redraws the day timeline
		renderEvents();
	}

	/** Load an event's full-rate clip from /api/events/<id>/clip and play from 0.25 s
	    before it starts. Switches the timeline to the event's day if needed.
	    The clip has one RMS value per half cycle, so max and min are the same list.
	    Also adds the Worst cycle / Cycle at playhead picker and the export buttons;
	    "Cycle at playhead" adds &at=<playhead> so the server exports that cycle.
	    The URL becomes /playback?event=<id> so the page can be reloaded or shared. */
	async function loadEvent(id) {
		setPlaying(false);
		$("pb-msg").className = "msg";
		$("pb-msg").textContent = "Loading event waveform...";
		try {
			const d = await PQ.api(`/api/events/${encodeURIComponent(id)}/clip`, { timeout: 30000 });
			// Float32Array: compact typed arrays, and subarray() in render() can slice them without copying
			const seg = { t0: d.t0, rate: d.rate, ln: Float32Array.from(d.ln), lg: Float32Array.from(d.lg), ng: Float32Array.from(d.ng) };
			const e = d.event;
			if (PQ.fmtDate(e.t_start) !== $("day").value) await loadDay(PQ.fmtDate(e.t_start));
			const enc = encodeURIComponent(e.id);
			show({
				mode: "event", event: e, segments: [seg],
				// the clip's rms/freq times are seconds from the clip start: make them epoch seconds
				rms: { t: d.rms.t.map((t) => d.t0 + t), max: d.rms.v, min: d.rms.v },
				freq: { t: d.freq.t.map((t) => d.t0 + t), v: d.freq.v },
				start: d.t0, end: d.t0 + seg.ln.length / d.rate,
			}, `${PQ.KIND_LABEL[e.kind] || e.kind} · ${PQ.fmtDateTime(e.t_start, true)}`,
			`${PQ.worst(e)} · ${PQ.fmtDuration(e.duration_s)} · full rate ${Math.round(d.rate)} samples/s${d.truncated ? " · clip truncated at 60 s" : ""}`,
			`<select id="pb-section" title="Which cycle Export CSV / ABW saves">
				<option value="worst">Worst cycle</option>
				<option value="playhead">Cycle at playhead</option>
			 </select>
			 <button class="btn sm primary" data-pb-export="csv">Export CSV</button>
			 <button class="btn sm primary" data-pb-export="abw">Export ABW</button>`,
			e.t_start - 0.25);
			for (const btn of document.querySelectorAll("[data-pb-export]")) {
				btn.onclick = () => {
					const at = $("pb-section").value === "playhead" ? `&at=${playhead.toFixed(4)}` : "";
					PQ.download(`/api/events/${enc}/export?format=${btn.dataset.pbExport}${at}`);
				};
			}
			history.replaceState(null, "", `/playback?event=${enc}`);
		} catch (err) {
			$("pb-msg").className = "msg err";
			$("pb-msg").textContent = err.message;
		}
	}

	/** Load t0..t1 (epoch s, at most 300 s per the server) of the continuous recording
	    from /api/range and put the playhead at startAt. The RMS/frequency charts use the
	    recording's 50 ms summary rows [t, rms_min, rms_max, freq, n-g].
	    Adds ◀ / ▶ buttons for the previous / next 2 minutes and an Export CSV button
	    (/api/range.csv). The URL becomes /playback?t=<playhead time>.
	    keepPlaying: used by the auto-advance in frame(): keep the play state across
	    the load and start playing again once the next 2 minutes are in. */
	async function loadRange(t0, t1, startAt, keepPlaying = false) {
		if (!keepPlaying) setPlaying(false);
		$("pb-msg").className = "msg";
		$("pb-msg").textContent = "Loading recording...";
		try {
			const d = await PQ.api(`/api/range?t0=${t0}&t1=${t1}`, { timeout: 30000 });
			if (!d.segments.length) throw new Error("Nothing was recorded at that time.");
			const segments = d.segments.map((s) => ({ t0: s.t0, rate: s.rate, ln: Float32Array.from(s.ln), lg: Float32Array.from(s.lg), ng: Float32Array.from(s.ng) }));
			const sum = d.summary;
			show({
				mode: "range", segments,
				rms: { t: sum.map((r) => r[0]), max: sum.map((r) => r[2]), min: sum.map((r) => r[1]) },
				freq: { t: sum.map((r) => r[0]), v: sum.map((r) => r[3]) },
				start: t0, end: t1,
			}, `Recording · ${PQ.fmtDateTime(t0)} – ${PQ.fmtTime(t1)}`,
			`continuous recording at ${Math.round(segments[0].rate)} samples/s${d.events.length ? ` · ${d.events.length} event(s) nearby` : ""}`,
			`<button class="btn sm" id="rg-prev">◀ ${RANGE_SECONDS / 60} min</button>
			 <button class="btn sm" id="rg-next">${RANGE_SECONDS / 60} min ▶</button>
			 <button class="btn sm" onclick="PQ.download('/api/range.csv?t0=${t0}&t1=${t1}')">Export CSV</button>`,
			startAt);
			$("rg-prev").onclick = () => loadRange(t0 - RANGE_SECONDS, t0);
			$("rg-next").onclick = () => loadRange(t1, t1 + RANGE_SECONDS);
			history.replaceState(null, "", `/playback?t=${Math.round(startAt ?? t0)}`);
			if (keepPlaying) setPlaying(true);
		} catch (err) {
			$("pb-msg").className = "msg err";
			$("pb-msg").textContent = err.message;
		}
	}

	// ============================================================== playhead
	// The playhead is a time in epoch seconds (variable "playhead"). Everything on
	// screen is drawn from it by render(): the scope window, the readouts, the scrub
	// bar and the marker lines. seek() moves it; the animation loop (frame) advances it.

	/** The segment that contains time t, or null if t falls in a gap in the recording. */
	function segmentAt(t) {
		return player?.segments.find((s) => t >= s.t0 && t < s.t0 + s.ln.length / s.rate) || null;
	}

	/** Binary search in a sorted list of times: index of the first entry at or after t
	    (the last index if t is past the end), or -1 for an empty list. */
	function nearest(times, t) {
		let lo = 0, hi = times.length - 1;
		if (hi < 0) return -1;
		while (lo < hi) {
			const mid = (lo + hi) >> 1;
			if (times[mid] < t) lo = mid + 1; else hi = mid;
		}
		return lo;
	}

	/** Move the playhead to t (kept inside the loaded start..end) and redraw. */
	function seek(t) {
		if (!player) return;
		playhead = Math.min(Math.max(t, player.start), player.end);
		render();
	}

	let lastRender = 0;
	/** Draw everything for the current playhead: scrub bar (0..10000 steps), time text,
	    3 cycles of waveform centred on the playhead, the readouts, and a redraw of the
	    RMS/frequency/day charts so their playhead lines move. */
	function render() {
		const span = player.end - player.start;
		$("pb-scrub").value = span > 0 ? Math.round(((playhead - player.start) / span) * 10000) : 0;
		$("pb-time").textContent = `${(playhead - player.start).toFixed(3)} s / ${span.toFixed(1)} s`;
		$("ro-time").textContent = PQ.fmtTime(playhead, true);

		const seg = segmentAt(playhead);
		if (seg) {
			// center = playhead as a (fractional) sample index; take 1.5 cycles each side
			const center = (playhead - seg.t0) * seg.rate;
			const half = Math.round((1.5 * seg.rate) / cfg.nominal_hz);
			const from = Math.max(0, Math.floor(center) - half);
			const to = Math.min(seg.ln.length, Math.floor(center) + half);
			const x = [];
			for (let i = from; i < to; i++) x.push(((i - center) / seg.rate) * 1000);
			scope.setData([x, Array.from(seg.ln.subarray(from, to)), Array.from(seg.lg.subarray(from, to)), Array.from(seg.ng.subarray(from, to))]);
			$("ro-inst").textContent = PQ.num(seg.ln[Math.min(seg.ln.length - 1, Math.floor(center))], 1, " V");
		} else {
			scope.setData([[], [], [], []]);
			$("ro-inst").textContent = "gap";
		}
		// RMS readout uses the max value of the summary row at the playhead
		const i = nearest(player.rms.t, playhead);
		const v = i >= 0 ? player.rms.max[i] : null;
		$("ro-rms").textContent = PQ.num(v, 2, " V");
		$("ro-pct").textContent = v == null ? "--" : `${((100 * v) / cfg.nominal_v).toFixed(1)}%`;
		const j = nearest(player.freq.t, playhead);
		$("ro-freq").textContent = PQ.num(j >= 0 ? player.freq.v[j] : null, 3, " Hz");
		rmsChart.redraw(false);
		freqChart.redraw(false);
		dayChart.redraw(false);
	}

	// ============================================================== play / pause and animation loop
	// Playing uses requestAnimationFrame: the browser calls frame() before each screen
	// refresh (about 60 times a second; paused while the tab is hidden). Each frame
	// moves the playhead by the real time since the last frame × the chosen speed,
	// so playback runs at the right speed however fast the computer draws.

	/** Start or stop playback. Starting at the end rewinds to the start first. */
	function setPlaying(on) {
		playing = on && !!player;
		$("pb-play").textContent = playing ? "⏸ Pause" : "▶ Play";
		if (playing) {
			if (playhead >= player.end - 1e-3) playhead = player.start;
			lastFrame = performance.now();
			requestAnimationFrame(frame);
		}
	}

	let lastFrame = 0;
	/** One animation step (now = ms timestamp from requestAnimationFrame). */
	function frame(now) {
		if (!playing) return;
		const dt = (now - lastFrame) / 1000;
		lastFrame = now;
		playhead += dt * Number($("pb-speed").value);
		if (playhead >= player.end) {
			// Range auto-advance: at the end of a 2-minute range, stop this loop and load
			// the next 2 minutes; loadRange(..., true) starts playing again when it arrives.
			// "playing" is cleared directly (not via setPlaying) so the button keeps showing Pause.
			// An event clip just stops at its end.
			if (player.mode === "range") {
				const t = player.end;
				playing = false;
				loadRange(t, t + RANGE_SECONDS, t, true);
				return;
			}
			playhead = player.end;
			setPlaying(false);
		}
		if (now - lastRender > 33) {             // ~30 updates per second
			lastRender = now;
			render();
		}
		if (playing) requestAnimationFrame(frame);
	}

	// ============================================================== controls
	// Buttons, scrub bar and keys: Space = play/pause, ← / → = one cycle back/forward.
	// Keys are ignored while typing in a box or using a list/slider, so they keep
	// their normal behaviour there.
	const cycle = () => 1 / cfg.nominal_hz;   // one cycle, in seconds
	$("pb-play").onclick = () => setPlaying(!playing);
	$("pb-start").onclick = () => seek(player.start);
	$("pb-back").onclick = () => { setPlaying(false); seek(playhead - cycle()); };
	$("pb-fwd").onclick = () => { setPlaying(false); seek(playhead + cycle()); };
	$("pb-scrub").oninput = () => {
		if (player) seek(player.start + ($("pb-scrub").value / 10000) * (player.end - player.start));
	};
	document.addEventListener("keydown", (e) => {
		if (!player || ["INPUT", "SELECT"].includes(e.target.tagName)) return;
		if (e.key === " ") { e.preventDefault(); setPlaying(!playing); }
		else if (e.key === "ArrowLeft") { setPlaying(false); seek(playhead - cycle()); }
		else if (e.key === "ArrowRight") { setPlaying(false); seek(playhead + cycle()); }
	});

	// ============================================================== start
	// Get the settings and the Pi's UTC offset once from /api/live, then open what the
	// URL asks for: ?event=<id> (e.g. a Play link on the Dashboard), ?t=<epoch s>
	// (a timeline moment), or else today's timeline.
	(async function init() {
		try {
			const live = await PQ.api("/api/live");
			PQ.tzOffset = live.tz_offset_s;
			cfg = live.settings;
			$("site-name").textContent = cfg.site_name;
		} catch (err) {
			$("day-msg").textContent = "Cannot reach the Pi: " + err.message;
		}
		const params = new URLSearchParams(location.search);
		const today = PQ.fmtDate(Date.now() / 1000);
		if (params.get("event")) {
			await loadDay(today);
			loadEvent(params.get("event"));
		} else if (params.get("t")) {
			const t = Number(params.get("t"));
			await loadDay(PQ.fmtDate(t));
			loadRange(t - 10, t - 10 + RANGE_SECONDS, t);
		} else {
			loadDay(today);
		}
	})();
})();

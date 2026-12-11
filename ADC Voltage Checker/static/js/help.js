/* Help button (top right of every page): a help panel that explains the nominal
   baseline, the event criteria with the live thresholds and each part of the
   page, plus a step-by-step walkthrough of the current page.
   Loaded on the Dashboard, Playback and Settings pages (not the wall display).
   The button, panel and tour boxes are all created here; the pages' HTML has none of them.
   The only request is GET /api/settings, each time the panel opens, for the live thresholds. */
"use strict";

(function () {
	// Which page we're on, from the URL path; picks the tour and the "This page" text.
	const PAGE = { "/": "dashboard", "/playback": "playback", "/settings": "settings" }[location.pathname.replace(/\/$/, "") || "/"] || "dashboard";

	// ============================================================== walkthrough steps per page
	// el: CSS selector; card: highlight the surrounding card instead of the element itself
	// title/text: shown in the tour box (text may contain HTML such as <b>).
	// Steps whose element is missing or hidden are skipped when the tour starts (see startTour).
	// To add a step, add a line here in the order it should appear.
	const TOURS = {
		dashboard: [
			{ el: ".nav", title: "Pages", text: "<b>Dashboard</b> shows the live power. <b>Playback</b> replays recorded events and the continuous recording. <b>Settings</b> holds calibration, the nominal voltage and the event limits." },
			{ el: ".pills", title: "Status", text: "<b>Monitoring</b> means samples are arriving from the ADC. <b>REC</b> shows the continuous recording is running. <b>Capturing event</b> appears while an event is being recorded at full rate." },
			{ el: "#clock", title: "Pi time", text: "All times on these pages are the Raspberry Pi's local time, not your computer's." },
			{ el: "#status-tile", title: "Line-Neutral voltage", text: "The main reading: Line-Neutral RMS voltage, refreshed every half cycle. The state word and coloured edge change to <b>SAG</b>, <b>SWELL</b>, <b>INTERRUPTION</b> or <b>BROWNOUT</b> while an event is happening. A <b>DISTORTION</b> flag appears while the wave is misshapen." },
			{ el: ".pctbar-wrap", title: "% of nominal", text: "The bar shows the voltage as a percentage of the nominal voltage. The marks are the interruption, sag and swell limits, so you can see how close the supply is to an event." },
			{ el: "#v-freq", card: ".tile", title: "Frequency", text: "Measured from the zero crossings of the waveform and averaged over the last 10 cycles." },
			{ el: "#v-ng", card: ".tile", title: "Neutral-Ground", text: "Voltage between neutral and ground (CH1). Normally only a few volts on wall power. A high value can mean a wiring or neutral problem and raises a <b>Neutral-Ground High</b> event." },
			{ el: "#v-lg", card: ".tile", title: "Line-Ground", text: "Voltage between line and ground (CH0). Line-Neutral is calculated as Line-Ground minus Neutral-Ground." },
			{ el: "#v-thd", card: ".tile", title: "THD", text: "Total harmonic distortion of Line-Neutral over the last 10 cycles: how far the wave is from a pure sine. Mains is usually 1-5%. Above the limit raises a <b>Distortion</b> event." },
			{ el: "#scope-chart", card: ".card", title: "Live waveform", text: "Three cycles of the actual waveform at full rate, starting at a rising zero crossing so it stays still. The red dashed lines are the spike limit." },
			{ el: "#event-list", card: ".card", title: "Recent events", text: "The latest events. An event that is still happening pulses. Click <b>Play</b> to replay one in Playback, or <b>Ack</b> to mark it as seen (the wall display only lists events that haven't been acknowledged). <b>Ack all</b> marks every event as seen at once, and <b>Delete all</b> permanently removes the recorded events." },
			{ el: "#rms-chart", card: ".card", title: "RMS voltage trend", text: "The last 10 minutes of Line-Neutral RMS (min/max per 50 ms) with the sag and swell limits drawn in." },
			{ el: "#freq-chart", card: ".card", title: "Frequency trend", text: "The last 10 minutes of frequency." },
			{ el: "#counts", card: ".card", title: "Today's events", text: "How many events of each type happened since midnight (Pi time)." },
			{ el: ".topbar .actions a", title: "Wall display", text: "Opens a large-text version of this page in a new tab, for a dedicated monitor. Use its <b>Fullscreen</b> button (or press F) there." },
			{ el: "#help-btn", title: "Help", text: "Open this any time for the event criteria, the live thresholds and this walkthrough." },
		],
		playback: [
			{ el: "#day-chart", card: ".card", title: "Timeline", text: "One day of Line-Neutral RMS (min/max per minute) with events marked. Use the arrows or the 📅 date button to change day; in the calendar, days with events have a coloured dot for each event type. <b>Hover an event line</b> to see what it was and click to play that event; <b>click anywhere else</b> to play that moment from the continuous recording (the shaded strip is what the player has loaded). <b>Drag across it</b> to zoom in on part of the day; double-click or <b>Whole day</b> zooms back out. Today's timeline updates by itself every 30 s." },
			{ el: "#player", title: "Player", text: "Plays the selected event or moment. Events play from the full-rate clip (about 8000 samples/s, 2 s before and after the event); timeline moments play from the continuous recording (about 600 samples/s)." },
			{ el: ".player-controls", title: "Controls", text: "Play/pause, step one cycle back or forward (← / → keys), choose the speed and drag the scrub bar. Slow speeds like 0.05× let you watch the waveform change cycle by cycle." },
			{ el: ".readouts", title: "Readouts", text: "The values at the playhead: RMS of the cycle, % of nominal, frequency and the instantaneous voltage." },
			{ el: "#pb-scope", title: "Waveform", text: "Three cycles around the playhead (white dashed line)." },
			{ el: "#pb-rms", title: "RMS and frequency", text: "RMS and frequency over the whole clip. The coloured dashed lines mark where the event starts and ends. Click to jump there." },
			{ el: "#pb-actions", title: "Export", text: "<b>Export CSV</b> and <b>Export ABW</b> download one cycle as a 1024-point waveform file for the Asterion's Virtual Panels. The picker chooses which: the event's <b>Worst cycle</b>, or the <b>Cycle at playhead</b> (move it with the scrub bar or ◀| |▶)." },
			{ el: "#ev-rows", card: ".card", title: "Events", text: "Every event of the chosen day. Filter by type, tick <b>Keep</b> to protect an event from the 30-day cleanup, click <b>Play</b> to load it, or export it for the Asterion. <b>Delete all events...</b> permanently removes every event (Keep events only if you tick the box)." },
		],
		settings: [
			{ el: "#cal-btn", card: ".card", title: "Calibration", text: "Feed a known, steady voltage (e.g. the Asterion at 120.0 V), type the true Line-Neutral value and click <b>Calibrate</b>. Both channel ratios are scaled together." },
			{ el: "[data-setting=nominal_v]", card: ".card", title: "Nominal & event limits", text: "The nominal voltage and frequency are the baseline that every percentage is measured against. The limits below decide what counts as a sag, swell, interruption, spike or Neutral-Ground High." },
			{ el: "#nominal-btn", title: "Use current reading as nominal", text: "Averages the last 2 seconds of Line-Neutral RMS and puts it in the nominal voltage box. Only do this while the supply is steady and normal." },
			{ el: "[data-setting=retention_days]", card: ".card", title: "Recording & storage", text: "How long recordings are kept (events marked <b>Keep</b> are never deleted), the free-space guard, the Asterion voltage range used to scale exports and the name shown in the header. <b>Delete all events...</b> clears the event list; the continuous recording stays." },
			{ el: "#system-stats", card: ".card", title: "System", text: "The sample reader, measured sample rate, samples read, missed samples and running time. A climbing missed count means the Pi is too busy to read every sample." },
			{ el: "#autosave-hint", title: "Automatic save", text: "There's no Save button: each setting saves as soon as you leave its box or press Enter, and a message pops up at the top to confirm it. If a value isn't allowed, the message says why and the box goes back to the saved value." },
			{ el: "#pi-time", card: ".card", title: "Pi date & time", text: "The Pi's clock stamps every event and recording. Sync it over the internet (NTP) or set it by hand if the network blocks NTP." },
			{ el: "#log-box", card: ".card", title: "Log", text: "Events and errors as text. Export the full log as .txt or .csv, or clear it." },
		],
	};

	// ============================================================== help panel content
	// Fixed text for the "This page" part of the panel, one entry per page.
	const PAGE_HELP = {
		dashboard: `
			<p>The top tile is the <b>Line-Neutral voltage</b> with its state (Normal, Sag, Swell, Interruption) and a bar showing it as a % of nominal with the event limits marked.
			Next to it are <b>Frequency</b>, <b>Neutral-Ground</b> (CH1) and <b>Line-Ground</b> (CH0).</p>
			<p>The <b>Live Waveform</b> shows 3 real cycles at full rate. <b>Events</b> lists the latest events; click one to replay it.
			The <b>RMS Voltage</b> and <b>Frequency</b> charts show the last 10 minutes, and <b>Today's Events</b> counts each type since midnight.</p>
			<p><b>Open Wall Display</b> opens a large-text page for a dedicated monitor, with a Fullscreen button.</p>`,
		playback: `
			<p>The <b>Timeline</b> shows one day; click it to play that moment from the continuous recording (about 600 samples/s).
			Click <b>Play</b> on an event to load its full-rate clip (about 8000 samples/s, from 2 s before to 2 s after the event).</p>
			<p>In the <b>Player</b>, use Play/Pause, the one-cycle step buttons (or ← / →), the speed list and the scrub bar. Click the RMS or frequency chart to jump.</p>
			<p>Tick <b>Keep</b> to protect an event from the automatic cleanup. <b>Export CSV</b> / <b>Export ABW</b> save the event's worst cycle as a waveform file for the Asterion; in the player you can choose <b>Cycle at playhead</b> to export any other cycle.</p>`,
		settings: `
			<p><b>Calibration</b> sets the divider ratios so the readings match a known voltage. <b>Nominal &amp; Event Limits</b> set the baseline and the event thresholds.
			<b>Recording &amp; Storage</b> sets how long data is kept and the Asterion export range. Changes save automatically when you leave a box or press Enter; a message at the top confirms each save.</p>
			<p><b>Pi Date &amp; Time</b> keeps the timestamps correct and the <b>Log</b> lists events and errors.</p>`,
	};

	/** p % of the nominal voltage, as volts text. */
	const pct = (p, nominal) => `${(nominal * p / 100).toFixed(1)} V`;

	/** The event criteria table, filled with the live settings c (from /api/settings).
	    It describes the rules in pqmon/dsp.py; if those change, update this text too. */
	function criteria(c) {
		const n = c.nominal_v;
		const peak = (c.spike_pct / 100 * n * Math.SQRT2).toFixed(0);
		const h = c.hysteresis_pct;
		return `
			<p class="help-lead">All limits are a percentage of the <b>nominal baseline</b> and are checked on the Line-Neutral RMS of each cycle, refreshed every half cycle
				(the U<sub>rms(1/2)</sub> method of IEC 61000-4-30). The percentages follow the EN 50160 power quality criteria. Values below are the live settings.</p>
			<table class="help-table">
				<thead><tr><th>Event</th><th>Starts when</th><th>Live threshold</th><th>Ends when</th></tr></thead>
				<tbody>
					<tr><td><b>Nominal baseline</b><br><small>V<sub>nom</sub></small></td>
						<td colspan="3">The normal supply voltage: <b>${PQ.num(n, 1)} V, ${PQ.num(c.nominal_hz, 0)} Hz</b>. It is a fixed value set on the Settings page
						(typed in, or "Use current reading as nominal", which averages 2 s of the live reading). It does not adapt by itself, so set it again if the supply changes.</td></tr>
					<tr><td><span class="tag SAG">Sag</span><br><small>(dip)</small></td>
						<td>RMS drops below <b>${c.sag_pct}%</b> but stays at or above ${c.interruption_pct}%</td>
						<td>${pct(c.interruption_pct, n)} ≤ V &lt; ${pct(c.sag_pct, n)}</td>
						<td>RMS is back above ${c.sag_pct + h}% (${pct(c.sag_pct + h, n)})</td></tr>
					<tr><td><span class="tag SWELL">Swell</span></td>
						<td>RMS rises above <b>${c.swell_pct}%</b></td>
						<td>V &gt; ${pct(c.swell_pct, n)}</td>
						<td>RMS is back below ${c.swell_pct - h}% (${pct(c.swell_pct - h, n)})</td></tr>
					<tr><td><span class="tag INTERRUPTION">Interruption</span></td>
						<td>RMS drops below <b>${c.interruption_pct}%</b>. A sag that falls this low becomes an interruption.</td>
						<td>V &lt; ${pct(c.interruption_pct, n)}</td>
						<td>RMS is back above ${c.sag_pct + h}% (${pct(c.sag_pct + h, n)})</td></tr>
					<tr><td><span class="tag BROWNOUT">Brownout</span><br><small>(long undervoltage)</small></td>
						<td>RMS stays below <b>${c.brownout_pct}%</b> for longer than <b>${PQ.fmtDuration(c.brownout_s)}</b>. A sag that lasts that long becomes a brownout. The start time is when the voltage first went low.</td>
						<td>V &lt; ${pct(c.brownout_pct, n)} for ${PQ.fmtDuration(c.brownout_s)}</td>
						<td>RMS is back above ${c.brownout_pct + h}% (${pct(c.brownout_pct + h, n)})</td></tr>
					<tr><td><span class="tag SPIKE">Spike</span></td>
						<td>The instantaneous Line-Neutral voltage goes above <b>${c.spike_pct}%</b> of the nominal peak (V<sub>nom</sub> × √2). A large spike can also show up as a short swell.</td>
						<td>|V| &gt; ${peak} V peak</td>
						<td>Short transient, logged once</td></tr>
					<tr><td><span class="tag NG_HIGH">Neutral-Ground High</span></td>
						<td>Neutral-Ground RMS rises above <b>${PQ.num(c.ng_warn_v, 1)} V</b>. Usually points to a wiring, neutral or load-balance problem.</td>
						<td>V<sub>N-G</sub> &gt; ${PQ.num(c.ng_warn_v, 1)} V</td>
						<td>Back below ${PQ.num(0.8 * c.ng_warn_v, 1)} V</td></tr>
					<tr><td><span class="tag DISTORTION">Distortion</span><br><small>(abnormal wave shape)</small></td>
						<td>Either check: a cycle's <b>shape</b> differs from the cycle before by more than <b>${c.shape_pct}%</b> (notch, clipped or flat top, ringing),
						or the <b>THD</b> over 10 cycles is above <b>${c.thd_pct}%</b> (steady harmonic distortion). Size is ignored, so a sag or brownout alone isn't distortion.
						Not checked for about 22 cycles after a sag/swell/interruption starts or ends, or after a spike, as those are already logged.</td>
						<td>shape &gt; ${c.shape_pct}% or THD &gt; ${c.thd_pct}%</td>
						<td>No misshapen cycle for 1 s and THD below ${PQ.num(0.9 * c.thd_pct, 1)}%</td></tr>
				</tbody>
			</table>
			<p class="hint"><b>Hysteresis (${h}%):</b> an event only ends once the voltage is back inside the limit by this margin, so a voltage hovering right at a limit doesn't start and stop dozens of events.</p>`;
	}

	// Fixed text shown on every page, below "This page".
	const GENERAL = `
		<h3>Measurements</h3>
		<ul>
			<li><b>Line-Ground</b> is CH0 and <b>Neutral-Ground</b> is CH1 of the ADC, each scaled by its divider ratio (Settings → Calibration).</li>
			<li><b>Line-Neutral</b> = Line-Ground − Neutral-Ground. This is the voltage the equipment sees and the one every event (except Neutral-Ground High) is based on.</li>
			<li><b>RMS</b> is calculated over one full cycle and refreshed every half cycle, so a dip as short as half a cycle is caught.</li>
			<li><b>Frequency</b> comes from the rising zero crossings of the waveform, averaged over 10 cycles.</li>
			<li><b>THD</b> (total harmonic distortion) is the size of harmonics 2 to 40 relative to the fundamental, measured over 10 cycles of Line-Neutral.</li>
			<li>The ADC samples at about <b>8000 samples/s</b> (about 133 per 60 Hz cycle).</li>
		</ul>
		<h3>Recording</h3>
		<ul>
			<li>The waveform is recorded <b>all the time at about 600 samples/s</b>, so any moment can be replayed from the Playback timeline.</li>
			<li>Each event is also saved at the <b>full rate</b>, from 2 s before it starts to 2 s after it ends (up to 60 s).</li>
			<li>Recordings older than <b>30 days</b> are deleted automatically, except events marked <b>Keep</b>.</li>
			<li><b>Delete all events...</b> (Dashboard, Playback, Settings) removes every event and its full-rate clip at once after you confirm. Events marked Keep stay unless you tick the box, and the continuous recording isn't touched.</li>
		</ul>
		<h3>Asterion export</h3>
		<ul>
			<li><b>Export CSV</b> / <b>Export ABW</b> on an event save its worst cycle as one 1024-point waveform file, named by date, time and event type,
				in the same format as Virtual Panels' Arbitrary Waveform files.</li>
			<li>In the player, switch the picker beside the export buttons to <b>Cycle at playhead</b> to export the cycle under the playhead instead
				(move it with the scrub bar or the ◀| |▶ one-cycle steps).</li>
			<li>Values are scaled to the Asterion voltage range set in Settings (1.0 = range × √2 peak).</li>
		</ul>`;

	// ============================================================== build the button and panel
	/** Add the Help button to the end of the header (.topbar), plus the slide-in panel
	    (.help-panel) and the dark shade behind it (.help-shade). Clicking the shade,
	    ✕ or Esc closes the panel. Runs once the page's HTML has loaded. */
	function build() {
		const topbar = document.querySelector(".topbar");
		if (!topbar) return;
		const button = document.createElement("button");
		button.className = "btn help-btn";
		button.id = "help-btn";
		button.type = "button";
		button.title = "Help: event criteria, live thresholds and a walkthrough of this page";
		button.innerHTML = '<span class="help-q">?</span> Help';
		topbar.appendChild(button);

		const panel = document.createElement("aside");
		panel.className = "help-panel";
		panel.hidden = true;
		panel.setAttribute("role", "dialog");
		panel.setAttribute("aria-label", "Help");
		panel.innerHTML = `
			<div class="help-head">
				<h2>Help</h2>
				<button class="btn primary" id="help-tour" type="button">▶ Start walkthrough</button>
				<button class="btn sm help-close" type="button" title="Close (Esc)">✕</button>
			</div>
			<div class="help-body">
				<h3>Power quality disruption criteria &amp; live thresholds</h3>
				<div id="help-criteria"><p class="hint">Loading the current settings...</p></div>
				<h3>This page</h3>
				${PAGE_HELP[PAGE]}
				${GENERAL}
			</div>`;
		document.body.appendChild(panel);
		const shade = document.createElement("div");
		shade.className = "help-shade";
		shade.hidden = true;
		document.body.appendChild(shade);

		const close = () => { panel.hidden = true; shade.hidden = true; };
		// The thresholds are fetched every time the panel opens, so they're never out of date.
		const open = async () => {
			panel.hidden = false;
			shade.hidden = false;
			try {
				const { settings } = await PQ.api("/api/settings");
				document.getElementById("help-criteria").innerHTML = criteria(settings);
			} catch (err) {
				document.getElementById("help-criteria").innerHTML = `<p class="msg err">Couldn't load the current settings: ${PQ.esc(err.message)}</p>`;
			}
		};
		button.onclick = () => (panel.hidden ? open() : close());
		shade.onclick = close;
		panel.querySelector(".help-close").onclick = close;
		panel.querySelector("#help-tour").onclick = () => { close(); startTour(); };
		document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !panel.hidden) close(); });
	}

	// ============================================================== walkthrough
	// Two extra elements while a tour runs:
	//   .tour-spot  a see-through box placed exactly over the current part. Its huge
	//               shadow (app.css) darkens the rest of the screen, so the part looks
	//               lit up. It ignores the mouse, so the page underneath still works.
	//   .tour-box   the text with Back / Next / Skip.
	// Both use position: fixed, i.e. screen coordinates, so they must be moved again
	// whenever the page scrolls or the window is resized (place()).
	let tour = null;                    // { steps, index, spot, box } while a tour runs, else null

	/** Start the walkthrough of this page. */
	function startTour() {
		const steps = TOURS[PAGE].map((s) => {
			let el = document.querySelector(s.el);
			if (el && s.card) el = el.closest(s.card) || el;
			return { ...s, node: el };
		}).filter((s) => s.node && s.node.getClientRects().length);   // skip parts that aren't shown right now
		if (!steps.length) return;

		const spot = document.createElement("div");
		spot.className = "tour-spot";
		const box = document.createElement("div");
		box.className = "tour-box";
		box.setAttribute("role", "dialog");
		document.body.append(spot, box);
		tour = { steps, index: 0, spot, box };

		box.addEventListener("click", (e) => {
			const action = e.target.dataset.tour;
			if (action === "next") go(tour.index + 1);
			else if (action === "back") go(tour.index - 1);
			else if (action === "end") endTour();
		});
		// "true" = capture phase: also catches scrolling inside inner boxes (e.g. a table),
		// and gets the keys before the page's own handlers.
		window.addEventListener("resize", place);
		window.addEventListener("scroll", place, true);
		document.addEventListener("keydown", tourKeys, true);
		go(0);
	}

	/** Tour keys: → or Enter = next, ← = back, Esc = stop. Other keys pass through. */
	function tourKeys(e) {
		if (!tour) return;
		if (e.key === "Escape") endTour();
		else if (e.key === "ArrowRight" || e.key === "Enter") go(tour.index + 1);
		else if (e.key === "ArrowLeft") go(tour.index - 1);
		else return;
		e.preventDefault();
		e.stopPropagation();       // keep the player's ←/→ shortcuts from firing too
	}

	/** Show step `index`: fill the tour box, scroll the part into the middle of the screen
	    and place the spotlight. Going past the last step ends the tour. */
	function go(index) {
		if (index < 0) return;
		if (index >= tour.steps.length) return endTour();
		tour.index = index;
		const step = tour.steps[index];
		const last = index === tour.steps.length - 1;
		tour.box.innerHTML = `
			<div class="tour-count">${index + 1} / ${tour.steps.length}</div>
			<h3>${step.title}</h3>
			<p>${step.text}</p>
			<div class="btns">
				<button class="btn sm" data-tour="end" type="button">Skip tour</button>
				<span class="spacer"></span>
				<button class="btn sm" data-tour="back" type="button" ${index === 0 ? "disabled" : ""}>◀ Back</button>
				<button class="btn sm primary" data-tour="next" type="button">${last ? "Done" : "Next ▶"}</button>
			</div>`;
		step.node.scrollIntoView({ block: "center", behavior: "smooth" });
		place();
		setTimeout(place, 400);    // again once the smooth scroll has finished
		tour.box.querySelector("[data-tour=next]").focus({ preventScroll: true });
	}

	/** Position the spotlight over the current part (with a 6 px margin) and the text box
	    next to it, kept at least 8 px inside the window. getBoundingClientRect() gives
	    screen coordinates, which match the position: fixed of both elements. */
	function place() {
		if (!tour) return;
		const r = tour.steps[tour.index].node.getBoundingClientRect();
		const pad = 6;
		Object.assign(tour.spot.style, { left: `${r.left - pad}px`, top: `${r.top - pad}px`, width: `${r.width + 2 * pad}px`, height: `${r.height + 2 * pad}px` });
		// the text box goes below the highlighted part, or above it if there's no room
		const box = tour.box.getBoundingClientRect();
		const margin = 14;
		let top = r.bottom + pad + margin;
		if (top + box.height > innerHeight - 8) top = r.top - pad - margin - box.height;
		// no room above either (a very tall part): put it over the top of the part, inside the window
		if (top < 8) top = Math.min(innerHeight - box.height - 8, Math.max(8, r.top + 8));
		const left = Math.min(Math.max(8, r.left), innerWidth - box.width - 8);
		Object.assign(tour.box.style, { left: `${left}px`, top: `${top}px` });
	}

	/** Remove the tour elements and listeners. */
	function endTour() {
		if (!tour) return;
		tour.spot.remove();
		tour.box.remove();
		window.removeEventListener("resize", place);
		window.removeEventListener("scroll", place, true);
		document.removeEventListener("keydown", tourKeys, true);
		tour = null;
	}

	document.addEventListener("DOMContentLoaded", build);
})();

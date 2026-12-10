/* Live view used by the dashboard (/) and the wall display (/wall).
   Fills whichever of these elements the page has:
     #site-name #pills #status-tile #v-freq #v-ng #v-lg #v-thd #counts #event-list #ack-all
     #scope-chart #rms-chart #freq-chart
   and also #v-nominal, #v-rate (wall only) and #delete-all (dashboard only).
   A missing element is simply skipped, so one script serves both pages.
   Data comes from four pollers at the bottom: /api/live (1 s), /api/scope (0.2 s),
   /api/trend (2 s) and the event list (3 s).                                     */
"use strict";

(function () {
	const PQ = window.PQ;
	const $ = (id) => document.getElementById(id);

	/** Start the live view. Called once by the page:
	    eventSource "recent"  -> Dashboard: the latest events (/api/events?limit=15).
	    eventSource "unacked" -> Wall: only events not yet acknowledged (/api/events/unacked,
	                             last 7 days); Play links open in a new tab so the wall stays put. */
	PQ.startLive = function ({ eventSource = "recent" } = {}) {
		// Defaults until the first /api/live reply brings the real settings.
		let cfg = { nominal_v: 120, nominal_hz: 60, sag_pct: 90, swell_pct: 110, interruption_pct: 10, spike_pct: 120 };
		let lastLive = null;                // last /api/live reply (its "active" list is used by the event list)

		// ------------------------------------------------------------ charts
		// Each chart is created only if its element is on the page (otherwise the
		// variable is null and its poller below is not started). The y ranges and
		// limit lines are functions, so they follow cfg when the settings change.

		// Live waveform: 3 cycles from /api/scope; x = ms since the rising zero crossing.
		// y range is fixed at ±135% of the nominal peak so the trace doesn't jump around.
		const scope = $("scope-chart") && PQ.chart($("scope-chart"), {
			xLabel: "ms from zero crossing", yLabel: "Volts",
			series: PQ.waveSeries(),
			yRange: () => { const r = Math.max(cfg.nominal_v * Math.SQRT2 * 1.35, 10); return [-r, r]; },
			hlines: () => PQ.spikeLines(cfg),
		});
		// RMS trend, last 10 minutes: max and min per 50 ms with the band filled between them.
		// The y range always includes the sag and swell lines.
		const rms = $("rms-chart") && PQ.chart($("rms-chart"), {
			time: true, yLabel: "Volts RMS (L-N)",
			series: [
				{ label: "Max", color: PQ.color("--series-ln"), width: 1.5 },
				{ label: "Min", color: PQ.color("--series-ln"), width: 1 },
			],
			bands: [[1, 2]],
			yRange: (u, min, max) => {
				const lo = Math.min(min ?? cfg.nominal_v, cfg.nominal_v * (cfg.sag_pct / 100) - 5);
				const hi = Math.max(max ?? cfg.nominal_v, cfg.nominal_v * (cfg.swell_pct / 100) + 5);
				return [Math.max(0, lo), hi];
			},
			hlines: () => [
				{ y: cfg.nominal_v * cfg.swell_pct / 100, color: PQ.color("--swell"), label: `Swell ${cfg.swell_pct}%` },
				{ y: cfg.nominal_v, color: "#6b7280", label: "Nominal", dash: [2, 4] },
				{ y: cfg.nominal_v * cfg.sag_pct / 100, color: PQ.color("--sag"), label: `Sag ${cfg.sag_pct}%` },
				{ y: cfg.nominal_v * cfg.interruption_pct / 100, color: PQ.color("--interruption"), label: "Interruption" },
			],
		});
		// Frequency trend, last 10 minutes; at least ±0.1 Hz around nominal so noise isn't magnified.
		const freq = $("freq-chart") && PQ.chart($("freq-chart"), {
			time: true, yLabel: "Hz",
			series: [{ label: "Frequency", color: PQ.color("--series-freq"), width: 1.5 }],
			yRange: (u, min, max) => PQ.freqRange(cfg, min, max),
			hlines: () => [{ y: cfg.nominal_hz, color: "#6b7280", label: `${cfg.nominal_hz} Hz`, dash: [2, 4] }],
		});

		// ------------------------------------------------------------ status tile
		/** Big Line-Neutral tile: reading, state word, coloured edge (CSS class = state),
		    the % of nominal bar and the SPIKE / N-G HIGH / DISTORTION flags. Fed from /api/live. */
		function renderStatus(live) {
			const tile = $("status-tile");
			if (!tile) return;
			const state = live.v_ln == null ? "NODATA" : live.state;
			tile.className = "tile status-tile " + state;
			tile.querySelector(".state").textContent = state === "NODATA" ? "NO DATA" : state === "NORMAL" ? "NORMAL" : PQ.KIND_LABEL[state].toUpperCase();
			tile.querySelector(".value").innerHTML = `${PQ.num(live.v_ln, 1)} <small>V L-N</small>`;
			tile.querySelector(".sub").textContent = live.pct == null ? "" : `${live.pct.toFixed(1)}% of ${cfg.nominal_v} V nominal`;
			// The bar's full width is 130% of nominal (more if the swell limit is high),
			// so the swell mark always has room. The marks are placed at the live limits.
			const bar = tile.querySelector(".pctbar");
			const span = Math.max(130, cfg.swell_pct + 15);
			const pos = (p) => `${Math.max(0, Math.min(100, (p / span) * 100))}%`;
			bar.querySelector(".fill").style.width = pos(live.pct ?? 0);
			bar.querySelector(".fill").style.background = PQ.color(PQ.KIND_COLOR[live.state] || "--ok");
			bar.querySelectorAll(".mark").forEach((m) => {
				const pct = cfg[m.dataset.limit] ?? 100;
				m.style.left = pos(pct);
				m.querySelector("span").textContent = `${pct}%`;
			});
			tile.querySelector(".flags").innerHTML = (live.spike_active ? '<span class="tag SPIKE">SPIKE</span>' : "") +
				(live.ng_high ? '<span class="tag NG_HIGH">N-G HIGH</span>' : "") +
				(live.distortion ? '<span class="tag DISTORTION">DISTORTION</span>' : "");
			tile.classList.toggle("stale", !!live.error);   // dims the reading (app.css .stale)
		}

		/** Set an element's text if the page has it. */
		function setText(id, text) { const el = $(id); if (el) el.textContent = text; }

		/** "Today's events" boxes: one per event type, from live.counts. */
		function renderCounts(counts) {
			const el = $("counts");
			if (!el) return;
			el.innerHTML = PQ.KIND_ORDER.map((k) =>
				`<div class="count kind-${k}"><b>${counts[k] || 0}</b><span>${PQ.KIND_LABEL[k]}</span></div>`).join("");
		}

		// ------------------------------------------------------------ events
		/** Rebuild the event list. Stored events come from /api/events (or /api/events/unacked
		    on the wall). Events still in progress are in /api/live's "active" list and may
		    not be in the database yet, so those are added at the top. In-progress events
		    pulse and get no Play/Ack buttons (their clip isn't saved until they end). */
		async function renderEvents() {
			const el = $("event-list");
			if (!el) return;
			const data = await PQ.api(eventSource === "unacked" ? "/api/events/unacked" : "/api/events?limit=15");
			const activeIds = new Set((lastLive?.active || []).map((e) => e.id));
			const list = [...(lastLive?.active || []).filter((e) => !data.events.some((d) => d.id === e.id))
				.map((e) => ({ ...e, t_start: e.start })), ...data.events];
			if (!list.length) {
				el.innerHTML = `<div class="calm">✔ ${eventSource === "unacked" ? "No unacknowledged events" : "No events recorded yet"}</div>`;
				return;
			}
			el.innerHTML = list.map((e) => {
				const active = activeIds.has(e.id) || e.t_end == null;
				return `<div class="ev kind-${e.kind} ${active ? "active" : ""}">
					<div class="grow">
						<div class="t"><span class="tag ${e.kind}">${PQ.esc(PQ.KIND_LABEL[e.kind] || e.kind)}</span> ${PQ.esc(PQ.worst(e))}</div>
						<div class="m">${PQ.fmtDateTime(e.t_start)} · ${active ? "in progress" : PQ.fmtDuration(e.duration_s)}${e.ack ? " · acknowledged" : ""}</div>
					</div>
					${active ? "" : `<a class="btn sm" href="/playback?event=${encodeURIComponent(e.id)}" target="${eventSource === "unacked" ? "_blank" : "_self"}">Play</a>`}
					${!e.ack && !active ? `<button class="btn sm" data-ack="${PQ.esc(e.id)}">Ack</button>` : ""}
				</div>`;
			}).join("");
		}
		// Ack buttons: one listener for the whole page, because the list is rebuilt every
		// few seconds. POST /api/events/<id> with { ack: true }, then refresh the list.
		document.addEventListener("click", async (e) => {
			const id = e.target?.dataset?.ack;
			if (!id) return;
			e.target.disabled = true;
			try { await PQ.api(`/api/events/${encodeURIComponent(id)}`, { method: "POST", body: { ack: true } }); } catch (err) { alert(err.message); }
			renderEvents();
		});
		// "Delete all" (dashboard) and "Ack all" (both pages): POST /api/events/delete-all and /api/events/ack-all.
		$("delete-all")?.addEventListener("click", () => PQ.deleteAllEvents());
		document.addEventListener("pq:events-deleted", () => { renderEvents().catch(console.warn); });
		const ackAll = $("ack-all");
		if (ackAll) ackAll.addEventListener("click", async () => {
			try {
				const { changed } = await PQ.api("/api/events/ack-all", { method: "POST", body: {} });
				PQ.toast(changed ? `${changed} event${changed === 1 ? "" : "s"} acknowledged` : "No events waiting to be acknowledged");
			} catch (err) {
				PQ.toast(err.message, false);
			}
			renderEvents();
		});

		// ------------------------------------------------------------ polling
		// PQ.poll (common.js) waits for each run to finish before the next, and slows to
		// every 5 s while the tab is hidden. Short timeouts so a missed answer is retried
		// quickly instead of holding up the next update.

		// Main readings every second: /api/live. Also brings the settings (cfg) and the Pi's
		// UTC offset, so the limit lines and the times follow changes made on the Settings page.
		PQ.poll(async () => {
			let live;
			try {
				live = await PQ.api("/api/live", { timeout: 4000 });
			} catch (err) {
				if (err.wake) return;                  // tab just came back; PQ.poll retries at once
				const pills = $("pills");
				if (pills) pills.innerHTML = '<span class="pill bad"><span class="dot"></span>Pi unreachable</span>';
				$("status-tile")?.classList.add("stale");
				return;
			}
			lastLive = live;
			cfg = live.settings;
			PQ.tzOffset = live.tz_offset_s;
			setText("site-name", cfg.site_name);
			PQ.renderPills($("pills"), live);
			renderStatus(live);
			setText("v-freq", PQ.num(live.frequency, 3, " Hz"));
			setText("v-ng", PQ.num(live.v_ng, 2, " V"));
			setText("v-lg", PQ.num(live.v_lg, 1, " V"));
			setText("v-thd", PQ.num(live.thd, 1, " %"));
			setText("v-nominal", `${cfg.nominal_v} V / ${cfg.nominal_hz} Hz`);
			setText("v-rate", `${Math.round(live.rate)} /s`);
			renderCounts(live.counts || {});
		}, 1000);

		// Waveform 5 times a second: /api/scope. x = sample index -> ms.
		if (scope) PQ.poll(async () => {
			const s = await PQ.api("/api/scope", { timeout: 3000 });
			if (!s.ln || !s.ln.length) return;
			const x = s.ln.map((_, i) => (i / s.rate) * 1000);
			scope.setData([x, s.ln, s.lg, s.ng]);
		}, 200);

		// Trends every 2 s: /api/trend, last 10 minutes, thinned by the server to ~1500 points.
		// Each row is [time, rms_min, rms_max, frequency] (one per 50 ms summary).
		if (rms || freq) PQ.poll(async () => {
			const { rows } = await PQ.api("/api/trend", { timeout: 4000 });
			const t = rows.map((r) => PQ.toChartTime(r[0]));
			if (rms) rms.setData([t, rows.map((r) => r[2]), rows.map((r) => r[1])]);
			if (freq) freq.setData([t, rows.map((r) => r[3])]);
		}, 2000);

		// Event list every 3 s.
		if ($("event-list")) PQ.poll(renderEvents, 3000);
	};
})();

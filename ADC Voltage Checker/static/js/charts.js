/* Chart helpers built on uPlot (static/vendor/uPlot.iife.min.js).
   uPlot draws on a <canvas>, so everything here works in canvas pixels. Pages call
   PQ.chart() to make a chart, then u.setData([x, y1, y2, ...]) to update it.
   Used by live.js (Dashboard, Wall) and playback.js. Not loaded on the Settings page. */
"use strict";

(function () {
	const PQ = window.PQ;
	/** Read a colour variable from app.css (:root), e.g. css("--sag"). */
	const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

	/** Common axis look (colours from app.css, Barlow font); extra overrides any part. */
	function axis(extra = {}) {
		return { stroke: css("--muted"), grid: { stroke: css("--grid"), width: 1 }, ticks: { stroke: css("--grid") }, font: "12px Barlow, sans-serif", ...extra };
	}

	// ------------------------------------------------------------ plugins
	// uPlot plugins hook into its drawing. Each takes a function, not a fixed list, and
	// calls it on every redraw, so lines follow the latest settings (limits, playhead).
	// Canvas pixels are screen pixels × devicePixelRatio, hence the multiplications.

	/** Draw horizontal reference lines: [{y, color, dash, label}] (y in data units). */
	function hlinesPlugin(getLines) {
		return {
			hooks: {
				draw: (u) => {
					const ctx = u.ctx;
					ctx.save();
					for (const line of getLines() || []) {
						if (line.y == null) continue;
						const y = u.valToPos(line.y, "y", true);
						if (y < u.bbox.top || y > u.bbox.top + u.bbox.height) continue;
						ctx.strokeStyle = line.color;
						ctx.lineWidth = 1 * devicePixelRatio;
						ctx.setLineDash((line.dash || [6, 4]).map((d) => d * devicePixelRatio));
						ctx.beginPath();
						ctx.moveTo(u.bbox.left, y);
						ctx.lineTo(u.bbox.left + u.bbox.width, y);
						ctx.stroke();
						if (line.label) {
							ctx.setLineDash([]);
							ctx.fillStyle = line.color;
							ctx.font = `${11 * devicePixelRatio}px Barlow, sans-serif`;
							// right-aligned so it doesn't sit on the y-axis numbers
							const w = ctx.measureText(line.label).width;
							ctx.fillText(line.label, u.bbox.left + u.bbox.width - w - 4 * devicePixelRatio, y - 3 * devicePixelRatio);
						}
					}
					ctx.restore();
				},
			},
		};
	}

	/** Vertical markers: [{x, color, width, dash}] (x in data units), e.g. events or the playhead.
	    An entry with x2 instead shades the span x..x2 with its fill colour. */
	function vlinesPlugin(getLines) {
		return {
			hooks: {
				draw: (u) => {
					const ctx = u.ctx;
					ctx.save();
					for (const line of getLines() || []) {
						if (line.x2 != null) {
							const left = Math.max(u.bbox.left, u.valToPos(line.x, "x", true));
							const right = Math.min(u.bbox.left + u.bbox.width, u.valToPos(line.x2, "x", true));
							if (right <= left) continue;
							ctx.fillStyle = line.fill;
							// at least 2 px wide, so a 2-minute span is still visible on a 24 h chart
							ctx.fillRect(left, u.bbox.top, Math.max(right - left, 2 * devicePixelRatio), u.bbox.height);
							continue;
						}
						const x = u.valToPos(line.x, "x", true);
						if (x < u.bbox.left || x > u.bbox.left + u.bbox.width) continue;
						ctx.strokeStyle = line.color;
						ctx.lineWidth = (line.width || 1.5) * devicePixelRatio;
						ctx.setLineDash(line.dash ? line.dash.map((d) => d * devicePixelRatio) : []);
						ctx.beginPath();
						ctx.moveTo(x, u.bbox.top);
						ctx.lineTo(x, u.bbox.top + u.bbox.height);
						ctx.stroke();
					}
					ctx.restore();
				},
			},
		};
	}

	// ------------------------------------------------------------ chart
	/** Keep the chart sized to its container (the .chart div; its height comes from app.css). */
	function autosize(u, el) {
		const fit = () => {
			const w = Math.max(100, el.clientWidth);
			const h = Math.max(100, el.clientHeight || 200);
			if (w !== u.width || h !== u.height) u.setSize({ width: w, height: h });
		};
		new ResizeObserver(fit).observe(el);
		fit();
	}

	/**
	 * Create a line chart.
	 * opts: series [{label, color, width, dash}], time (x is epoch s, shown in Pi time),
	 *       xLabel, yLabel, yRange [min,max] or fn, hlines(), vlines(), bands [[upperIdx, lowerIdx]], onClick(xValue),
	 *       onZoom(xMin, xMax) (enables drag-to-select)
	 * Returns the uPlot object. Data is [xValues, series1Values, series2Values, ...].
	 * A band fills between two series (used for the RMS min/max envelope).
	 * For time charts, pass x through PQ.toChartTime() first (see the bottom of this file).
	 */
	PQ.chart = function (el, opts) {
		const plugins = [];
		if (opts.hlines) plugins.push(hlinesPlugin(opts.hlines));
		if (opts.vlines) plugins.push(vlinesPlugin(opts.vlines));
		// opts.onZoom(xMin, xMax): dragging across the chart draws uPlot's selection box;
		// when the mouse is let go the box is cleared and onZoom gets its x range (the page
		// decides what to show). Narrow drags (under 6 px) count as clicks, not zooms.
		const drag = opts.onZoom ? { x: true, y: false, setScale: false } : { x: false, y: false };
		const hooks = opts.onZoom ? {
			setSelect: [(u) => {
				const { left, width } = u.select;
				if (width < 6) return;
				u.setSelect({ left: 0, width: 0, top: 0, height: 0 }, false);
				opts.onZoom(u.posToVal(left, "x"), u.posToVal(left + width, "x"));
			}],
		} : {};
		const u = new uPlot({
			width: el.clientWidth || 600,
			height: el.clientHeight || 200,
			legend: { show: false },          // the pages draw their own legends in HTML
			// drag-to-zoom only with onZoom; no dots at the cursor; uPlot's own double-click
			// (reset to the data's extent) is switched off, pages handle double-clicks themselves
			cursor: { drag, points: { show: false }, bind: { dblclick: () => null } },
			hooks,
			scales: {
				x: { time: !!opts.time },
				// range functions get the data min/max (auto on); a fixed [min, max] doesn't need it
				y: { auto: !Array.isArray(opts.yRange), range: opts.yRange },
			},
			// uPlot formats time axes in UTC; x values are shifted to Pi local time below
			tzDate: (ts) => uPlot.tzDate(new Date(ts * 1e3), "Etc/UTC"),
			axes: [
				axis({ label: opts.xLabel, labelSize: opts.xLabel ? 18 : 0 }),
				axis({ label: opts.yLabel, labelSize: opts.yLabel ? 18 : 0, size: 56 }),
			],
			series: [{}, ...opts.series.map((s) => ({
				label: s.label, stroke: s.color, width: s.width || 1.5, dash: s.dash,
				spanGaps: false, points: { show: false },   // null values leave a gap instead of a joining line
			}))],
			bands: (opts.bands || []).map(([a, b]) => ({ series: [a, b], fill: "rgba(33,177,243,0.18)" })),
			plugins,
		}, [[], ...opts.series.map(() => [])], el);
		autosize(u, el);
		// u.over is uPlot's transparent layer over the plot area; turn the click position into an x value
		if (opts.onClick) {
			// a drag (zoom) also ends with a click event: ignore clicks that moved more than 5 px
			let downX = 0;
			u.over.addEventListener("mousedown", (e) => { downX = e.clientX; });
			u.over.addEventListener("click", (e) => {
				if (Math.abs(e.clientX - downX) > 5) return;
				const rect = u.over.getBoundingClientRect();
				opts.onClick(u.posToVal(e.clientX - rect.left, "x"));
			});
			u.over.style.cursor = "pointer";
		}
		return u;
	};

	// ------------------------------------------------------------ time axis offset
	// uPlot is told (tzDate above) to label time axes in UTC. Adding the Pi's UTC offset
	// (PQ.tzOffset) to every x value makes those UTC labels read as the Pi's local time,
	// whatever timezone the browser is in. So: toChartTime() on data going into a chart,
	// fromChartTime() on an x value coming out of one (e.g. a click), before using it
	// with the API, which always works in real epoch seconds.
	/** Shift epoch seconds so uPlot's UTC formatting shows the Pi's local time. */
	PQ.toChartTime = (t) => t + PQ.tzOffset;
	PQ.fromChartTime = (t) => t - PQ.tzOffset;

	PQ.color = css;                     // pages use PQ.color("--sag") etc. for series colours

	// ------------------------------------------------------------ shared chart pieces
	// Used by both the Dashboard/Wall (live.js) and Playback (playback.js), so the
	// waveform charts look the same everywhere.

	/** The three waveform series: L-N (solid), L-G (dashed), N-G. */
	PQ.waveSeries = () => [
		{ label: "L-N", color: css("--series-ln"), width: 2 },
		{ label: "L-G", color: css("--series-lg"), width: 1, dash: [5, 4] },
		{ label: "N-G", color: css("--series-ng"), width: 1 },
	];

	/** Red dashed lines at ± the spike limit (spike_pct of the nominal peak) for hlines. */
	PQ.spikeLines = (cfg) => {
		const y = (cfg.spike_pct / 100) * cfg.nominal_v * Math.SQRT2;
		return [{ y, color: css("--spike"), label: "Spike" }, { y: -y, color: css("--spike") }];
	};

	/** Frequency y-range: the data, but always at least nominal ± 0.1 Hz. */
	PQ.freqRange = (cfg, min, max) => [Math.min(min ?? cfg.nominal_hz, cfg.nominal_hz - 0.1), Math.max(max ?? cfg.nominal_hz, cfg.nominal_hz + 0.1)];
})();

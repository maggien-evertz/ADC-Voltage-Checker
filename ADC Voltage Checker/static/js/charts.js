/* Chart helpers built on uPlot (static/vendor/uPlot.iife.min.js). */
"use strict";

(function () {
	const PQ = window.PQ;
	const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

	function axis(extra = {}) {
		return { stroke: css("--muted"), grid: { stroke: css("--grid"), width: 1 }, ticks: { stroke: css("--grid") }, font: "12px Barlow, sans-serif", ...extra };
	}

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

	/** Vertical markers: [{x, color, width}] (x in data units), e.g. events or the playhead. */
	function vlinesPlugin(getLines) {
		return {
			hooks: {
				draw: (u) => {
					const ctx = u.ctx;
					ctx.save();
					for (const line of getLines() || []) {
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

	/** Keep the chart sized to its container. */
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
	 * opts: series [{label, color, width, fill, dash}], time (x is epoch s, shown in Pi time),
	 *       xLabel, yLabel, yRange [min,max] or fn, hlines(), vlines(), bands [[upperIdx, lowerIdx]], onClick(xValue)
	 */
	PQ.chart = function (el, opts) {
		const plugins = [];
		if (opts.hlines) plugins.push(hlinesPlugin(opts.hlines));
		if (opts.vlines) plugins.push(vlinesPlugin(opts.vlines));
		const u = new uPlot({
			width: el.clientWidth || 600,
			height: el.clientHeight || 200,
			legend: { show: false },
			cursor: { drag: { x: false, y: false }, points: { show: false } },
			scales: {
				x: { time: !!opts.time, range: opts.xRange },
				// range functions get the data min/max (auto on); a fixed [min, max] doesn't need it
				y: { auto: !Array.isArray(opts.yRange), range: opts.yRange },
			},
			// uPlot formats time axes in UTC; x values are shifted to Pi local time below
			tzDate: (ts) => uPlot.tzDate(new Date(ts * 1e3), "Etc/UTC"),
			axes: [
				axis({ label: opts.xLabel, labelSize: opts.xLabel ? 18 : 0, values: opts.xValues }),
				axis({ label: opts.yLabel, labelSize: opts.yLabel ? 18 : 0, size: 56 }),
			],
			series: [{}, ...opts.series.map((s) => ({
				label: s.label, stroke: s.color, width: s.width || 1.5, fill: s.fill, dash: s.dash,
				spanGaps: false, points: { show: false },
			}))],
			bands: (opts.bands || []).map(([a, b]) => ({ series: [a, b], fill: opts.bandFill || "rgba(33,177,243,0.18)" })),
			plugins,
		}, opts.data || [[], ...opts.series.map(() => [])], el);
		autosize(u, el);
		if (opts.onClick) {
			u.over.addEventListener("click", (e) => {
				const rect = u.over.getBoundingClientRect();
				opts.onClick(u.posToVal(e.clientX - rect.left, "x"));
			});
			u.over.style.cursor = "pointer";
		}
		return u;
	};

	/** Shift epoch seconds so uPlot's UTC formatting shows the Pi's local time. */
	PQ.toChartTime = (t) => t + PQ.tzOffset;
	PQ.fromChartTime = (t) => t - PQ.tzOffset;

	PQ.color = css;
})();

// Line-movement charts for the game page (Chart.js 4, no date adapter: x = epoch ms).
function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

const SERIES = ["--series-1", "--series-2", "--series-3"]; // fixed order, never cycled

function fmtTime(ms) {
  return new Date(ms).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

function buildChart(canvasId, legendId, seriesMap, opts) {
  const all = Object.keys(seriesMap);                       // color follows the source, not its rank
  const names = all.filter(n => seriesMap[n].length);
  const el = document.getElementById(canvasId);
  if (!names.length) {
    el.parentElement.innerHTML = '<div class="muted small">No snapshots yet: history builds with each refresh.</div>';
    return;
  }
  const text2 = cssVar("--text-secondary"), grid = cssVar("--grid");
  const datasets = names.map(n => {
    const color = cssVar(SERIES[all.indexOf(n)]);
    const pts = seriesMap[n].map(p => ({ x: Date.parse(p.x), y: p.y }));
    return {
      label: n, data: pts, borderColor: color, backgroundColor: color, borderWidth: 2,
      stepped: opts.stepped ? "before" : false, tension: 0,
      pointRadius: pts.length < 3 ? 4 : 0, pointHoverRadius: 5,
      pointBorderColor: cssVar("--surface-1"), pointBorderWidth: 2,
    };
  });
  // legend (>= 2 series); text stays in text ink, the swatch carries identity
  const lg = document.getElementById(legendId);
  if (names.length > 1) {
    lg.innerHTML = names.map(n => `<span><span class="sw" style="background:${cssVar(SERIES[all.indexOf(n)])}"></span>${n}</span>`).join("");
  }
  // a single snapshot: pad the time axis +/- 12h so it reads as a point in time
  const xs = datasets.flatMap(d => d.data.map(p => p.x));
  let xmin = Math.min(...xs), xmax = Math.max(...xs);
  if (xmax - xmin < 3600e3) { xmin -= 12 * 3600e3; xmax += 12 * 3600e3; }
  new Chart(el, {
    type: "line",
    data: { datasets },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            title: items => fmtTime(items[0].parsed.x),
            label: c => ` ${c.dataset.label}: ${opts.fmt(c.parsed.y)}`,
          },
        },
      },
      scales: {
        x: { type: "linear", min: xmin, max: xmax, grid: { color: grid, drawTicks: false }, border: { display: false },
             ticks: { color: text2, maxTicksLimit: 5, callback: v => fmtTime(v) } },
        y: { grid: { color: grid }, border: { display: false }, suggestedMin: opts.min, suggestedMax: opts.max,
             ticks: { color: text2, maxTicksLimit: 6, callback: v => opts.fmt(v) } },
      },
    },
  });
}

async function loadGameCharts(url) {
  const r = await fetch(url);
  const d = await r.json();
  const spreadFmt = v => (v === 0 ? "PK" : (v > 0 ? "+" : "") + Number(v).toFixed(1));
  buildChart("ch-spread", "lg-spread", d.spread, { stepped: true, fmt: spreadFmt });
  buildChart("ch-prob", "lg-prob", d.prob, { stepped: false, fmt: v => (v * 100).toFixed(0) + "%" });
  buildChart("ch-total", "lg-total", d.total, { stepped: true, fmt: v => Number(v).toFixed(1) });
}

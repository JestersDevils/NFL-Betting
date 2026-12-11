// Shared by the Live trading and Strategy results pages: formatting, POST helper, per-game ladder charts.
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const money = v => (v === null || v === undefined) ? "–" : (v < 0 ? "−$" : "$") + Math.abs(v).toFixed(2);
const smoney = v => (v === null || v === undefined) ? "–" : (v >= 0 ? "+" : "−") + "$" + Math.abs(v).toFixed(2);
const pct = v => (v === null || v === undefined) ? "–" : (v * 100).toFixed(1) + "%";
const cents = v => (v === null || v === undefined) ? "–" : (v * 100).toFixed(0) + "¢";
const cls = v => v > 0 ? "ev-pos" : v < 0 ? "" : "muted";
const fmtTime = iso => new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
function cssVar(n) { return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); }


const CSRF = document.querySelector('meta[name="csrf-token"]').content;
async function post(url, body, json = true) {
  const opts = { method: "POST", headers: { "X-CSRF-Token": CSRF } };
  if (body) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  const r = await fetch(url, opts);
  return json ? r.json() : r;
}

// ---- per-game ladder charts ----------------------------------------------------------------------
const ladderCharts = {};
let openGame = null;

function ladderChart(id, legendId, model, kalshi, poly, xLabel, fmtX) {
  const c1 = cssVar("--series-1"), c2 = cssVar("--series-2"), c3 = cssVar("--series-3"), grid = cssVar("--grid"), text2 = cssVar("--text-secondary");
  $(legendId).innerHTML = `<span><span class="sw" style="background:${c1}"></span>Model</span>` +
                          `<span><span class="sw" style="background:${c2}; height:8px; width:8px; border-radius:50%"></span>Kalshi mid price</span>` +
                          (poly.length ? `<span><span class="sw" style="background:${c3}; height:8px; width:8px; clip-path:polygon(50% 0,100% 100%,0 100%)"></span>Polymarket mid (pricing only)</span>` : "");
  if (ladderCharts[id]) ladderCharts[id].destroy();
  ladderCharts[id] = new Chart($(id), {
    type: "scatter",
    data: { datasets: [
      { label: "Model", data: model, showLine: true, borderColor: c1, backgroundColor: c1, borderWidth: 2, pointRadius: 0, pointHoverRadius: 0 },
      { label: "Kalshi", data: kalshi, borderColor: cssVar("--surface-1"), backgroundColor: c2, borderWidth: 2, pointRadius: 5, pointHoverRadius: 7 },
      { label: "Polymarket", data: poly, pointStyle: "triangle", borderColor: cssVar("--surface-1"), backgroundColor: c3, borderWidth: 2, pointRadius: 6, pointHoverRadius: 8 },
    ] },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      plugins: { legend: { display: false },
        tooltip: { callbacks: { label: c => c.datasetIndex >= 1
          ? ` ${c.datasetIndex === 1 ? "Kalshi" : "Polymarket"} ${c.raw.label}: ${(c.parsed.y * 100).toFixed(1)}%`
          : ` Model at ${fmtX(c.parsed.x)}: ${(c.parsed.y * 100).toFixed(1)}%` } } },
      scales: {
        x: { type: "linear", title: { display: true, text: xLabel, color: text2 }, grid: { color: grid }, border: { display: false },
             ticks: { color: text2, callback: v => fmtX(v) } },
        y: { min: 0, max: 1, grid: { color: grid }, border: { display: false }, ticks: { color: text2, callback: v => (v * 100) + "%" } },
      },
    },
  });
}

async function showGame(gid, onShown) {
  const r = await fetch("/api/trading/game/" + encodeURIComponent(gid));
  const d = await r.json();
  if (d.error) { alert(d.error); return; }
  openGame = gid;
  history.replaceState(null, "", "#game=" + encodeURIComponent(gid));
  $("game-card").style.display = "";
  $("game-title").textContent = d.matchup;
  $("game-sub").textContent = `${fmtTime(d.kickoff)} · model: ${d.home} median margin ${d.median_margin >= 0 ? "+" : ""}${d.median_margin.toFixed(1)}` +
    (d.fair_total ? `, fair total ${d.fair_total.toFixed(1)}` : "") +
    (d.market_home_spread !== null ? ` · books: ${d.home} ${d.market_home_spread > 0 ? "+" : ""}${d.market_home_spread}, total ${d.market_total ?? "–"}` : "");
  $("ladder-spread-title").textContent = `P(${d.home} margin > x)  (x < 0 means ${d.away} wins by less than |x|)`;
  ladderChart("ch-ladder-s", "lg-ladder-s", d.spread_model, d.spread_kalshi, d.spread_poly, `${d.home} margin (points)`, v => (v > 0 ? "+" : "") + v);
  ladderChart("ch-ladder-t", "lg-ladder-t", d.total_model, d.total_kalshi, d.total_poly, "Total points", v => v);
  if (onShown) onShown(gid);
  $("game-card").scrollIntoView({ behavior: "smooth", block: "start" });
}

function hideGame() {
  $("game-card").style.display = "none"; openGame = null; history.replaceState(null, "", location.pathname + location.hash.replace(/#?game=[^&]*/, ""));
}

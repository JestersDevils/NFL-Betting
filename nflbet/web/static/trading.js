// Live trading screen: polls /api/trading/state every 5 s and re-renders.
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const money = v => (v === null || v === undefined) ? "–" : (v < 0 ? "−$" : "$") + Math.abs(v).toFixed(2);
const smoney = v => (v === null || v === undefined) ? "–" : (v >= 0 ? "+" : "−") + "$" + Math.abs(v).toFixed(2);
const pct = v => (v === null || v === undefined) ? "–" : (v * 100).toFixed(1) + "%";
const cents = v => (v === null || v === undefined) ? "–" : (v * 100).toFixed(0) + "¢";
const cls = v => v > 0 ? "ev-pos" : v < 0 ? "" : "muted";
const fmtTime = iso => new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
function cssVar(n) { return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); }

let chart = null, formFilled = false, last = null;

async function post(url, body, json = true) {
  const opts = { method: "POST" };
  if (body) { opts.headers = { "Content-Type": "application/json" }; opts.body = JSON.stringify(body); }
  const r = await fetch(url, opts);
  return json ? r.json() : r;
}

function render(st) {
  last = st;
  const s = st.settings, p = st.portfolio;
  // banner
  const pill = $("mode-pill");
  pill.textContent = s.mode.toUpperCase();
  pill.className = "mode-pill " + s.mode;
  $("banner").className = "mode-banner " + (s.mode === "paper" ? "" : s.mode);
  $("mode-text").textContent = s.mode === "live" ? "Real-money orders on Kalshi" :
    s.mode === "demo" ? "Kalshi demo exchange (fake money)" : "Simulated fills; nothing is sent to Kalshi";
  const ab = $("auto-btn");
  ab.textContent = s.auto ? "ON" : "OFF";
  ab.className = s.auto ? "small" : "secondary small";
  $("resume-btn").style.display = s.killed ? "" : "none";
  $("kill-btn").disabled = s.killed;
  $("halt").style.display = s.halt_reason ? "" : "none";
  $("halt").textContent = s.halt_reason ? "Auto-trading halted: " + s.halt_reason : "";
  $("err").style.display = st.error ? "" : "none";
  $("err").textContent = st.error || "";
  $("cycle-text").textContent = st.last_cycle
    ? `Last scan ${fmtTime(st.last_cycle.ts)} · ${st.last_cycle.opps} prices · ${st.last_cycle.placed} orders · model inputs ${st.last_refresh ? fmtTime(st.last_refresh) : "never"}`
    : "waiting for first scan…";

  // tiles
  $("t-equity").textContent = money(p.equity);
  $("t-equity-note").textContent = s.mode === "paper" ? `bankroll ${money(s.paper_bankroll)}` : "cash + positions at bid";
  $("t-cash").textContent = money(p.cash);
  $("t-exp").textContent = money(p.exposure);
  $("t-exp-note").textContent = `limit ${money(s.max_total)} · ${money(s.max_per_game)}/game`;
  $("t-day").innerHTML = `<span class="${cls(st.day_pnl)}">${smoney(st.day_pnl)}</span>`;
  $("t-day-note").textContent = `stop at −$${Number(s.daily_loss_limit).toFixed(2)}`;
  $("t-npos").textContent = p.positions.length;
  $("t-real").textContent = p.realized !== null && p.realized !== undefined ? `realized ${smoney(p.realized)}` : "";

  // positions
  let h = `<tr><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Cost</th><th class="num">Mark</th><th class="num">Model p</th><th class="num">Unreal. P&L</th></tr>`;
  for (const x of p.positions) {
    h += `<tr><td>${esc(x.description || x.ticker)}<br><span class="muted small">${esc(x.ticker)}</span></td><td>${x.side}</td>
      <td class="num">${Number(x.count).toFixed(0)}</td><td class="num">${money(x.cost)}</td><td class="num">${cents(x.mark)}</td>
      <td class="num">${pct(x.model_p)}</td><td class="num ${cls(x.pnl)}">${smoney(x.pnl)}</td></tr>`;
  }
  if (!p.positions.length) h += `<tr><td colspan="7" class="muted">No open positions.</td></tr>`;
  $("pos-table").innerHTML = h;

  // resting
  $("resting-box").style.display = st.resting.length ? "" : "none";
  $("rest-table").innerHTML = `<tr><th>Ticker</th><th>Side</th><th class="num">Price</th><th class="num">Remaining</th><th></th></tr>` +
    st.resting.map(o => `<tr><td>${esc(o.ticker)}</td><td>${esc(o.book_side)}</td><td class="num">${esc(o.yes_price_dollars)}</td>
      <td class="num">${esc(o.remaining_count_fp)}</td><td><button class="secondary small" data-cancel="${esc(o.order_id)}" data-ticker="${esc(o.ticker)}">Cancel</button></td></tr>`).join("");

  // opportunities
  const onlyPos = $("only-pos").checked, onlyOk = $("only-ok").checked;
  let rows = st.opportunities.filter(o => (!onlyPos || o.ev > 0) && (!onlyOk || o.ok))
    .sort((a, b) => (b.ok - a.ok) || (b.ev - a.ev));  // tradeable first, then by EV
  h = `<tr><th>Game</th><th>Kickoff</th><th>Contract</th><th>Buy</th><th class="num">Price</th><th class="num">Model p</th>
       <th class="num">Edge</th><th class="num">EV / $1</th><th class="num">Order</th><th>Status</th><th></th></tr>`;
  for (const o of rows.slice(0, 120)) {
    h += `<tr><td>${esc(o.matchup)}</td><td class="muted small">${fmtTime(o.kickoff)}</td>
      <td>${esc(o.description)}<br><span class="muted small">${esc(o.ticker)}</span></td><td><b>${o.side}</b></td>
      <td class="num">${cents(o.price)}</td><td class="num">${pct(o.p)}</td><td class="num ${cls(o.edge)}">${(o.edge * 100).toFixed(1)}¢</td>
      <td class="num ${cls(o.ev)}">${o.ev >= 0 ? "+" : ""}${o.ev.toFixed(3)}</td>
      <td class="num">${o.ok ? `${o.count} × ${cents(o.price)}<br><span class="muted small">${money(o.cost)}</span>` : ""}</td>
      <td>${o.ok ? '<span class="badge good">ready</span>' : `<span class="blocked">${esc(o.reason)}</span>`}</td>
      <td>${o.ok ? `<button class="small" data-trade="${esc(o.ticker)}" data-side="${o.side}" data-desc="${esc(o.description)}" data-cost="${o.cost}">Trade</button>` : ""}</td></tr>`;
  }
  if (!rows.length) h += `<tr><td colspan="11" class="muted">No contracts match. The first scan runs at startup and then every cycle.</td></tr>`;
  $("opp-table").innerHTML = h;

  // order log
  $("log-table").innerHTML = `<tr><th>Time</th><th>Mode</th><th>Source</th><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Price</th><th class="num">EV</th><th>Status</th><th class="num">Filled</th><th class="num">Fees</th><th>Error</th></tr>` +
    (st.orders.length ? st.orders.map(o => `<tr><td class="small">${fmtTime(o.ts)}</td><td>${esc(o.mode)}</td><td>${esc(o.source)}</td>
      <td>${esc(o.description)}<br><span class="muted small">${esc(o.ticker)}</span></td><td>${esc(o.side)}</td><td class="num">${o.count}</td>
      <td class="num">${cents(o.price)}</td><td class="num">${o.ev?.toFixed(3) ?? ""}</td>
      <td><span class="badge ${o.status === "filled" ? "good" : o.status === "partial" ? "warn" : o.status === "unfilled" ? "neutral" : "bad"}">${esc(o.status)}</span></td>
      <td class="num">${o.fill_count ?? ""}</td><td class="num">${o.fees != null ? money(o.fees) : ""}</td><td class="wrap small">${esc(o.error || "")}</td></tr>`).join("")
      : `<tr><td colspan="12" class="muted">No orders yet in this mode.</td></tr>`);

  // settled (paper)
  $("settled-card").style.display = st.settled.length ? "" : "none";
  $("settled-table").innerHTML = `<tr><th>Settled</th><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Cost + fees</th><th class="num">Payout</th><th class="num">P&L</th></tr>` +
    st.settled.map(x => { const pl = x.payout - x.cost - x.fees; return `<tr><td class="small">${fmtTime(x.settled_at)}</td><td>${esc(x.description)}</td><td>${x.side}</td>
      <td class="num">${x.count}</td><td class="num">${money(x.cost + x.fees)}</td><td class="num">${money(x.payout)}</td><td class="num ${cls(pl)}">${smoney(pl)}</td></tr>`; }).join("");

  // forms (fill once so polling never overwrites what you're typing)
  if (!formFilled) {
    const f = $("limits-form");
    for (const k of ["stake", "max_per_game", "max_total", "daily_loss_limit", "min_ev", "min_edge", "max_positions_per_game", "min_price", "max_price", "cutoff_min", "max_stale_min", "paper_bankroll"])
      f.elements[k].value = s[k];
    for (const k of ["game", "spread", "total"]) f.elements["kind_" + k].checked = s.kinds.includes(k);
    document.querySelector(`input[name=mode][value=${s.mode}]`).checked = true;
    $("mode-live").disabled = !st.allow_live || !st.has_live_keys;
    $("mode-demo").disabled = !st.has_demo_keys;
    $("keys-note").textContent = [
      st.has_demo_keys ? "Demo keys found." : "No demo keys in .env.",
      st.has_live_keys ? "Live keys found." : "No live keys in .env.",
      st.allow_live ? "KALSHI_ALLOW_LIVE=1." : "Live disabled (KALSHI_ALLOW_LIVE=0).",
    ].join(" ");
    formFilled = true;
  }
  renderEquity(st.equity);
}

function renderEquity(points) {
  const data = points.map(p => ({ x: Date.parse(p.ts), y: p.equity }));
  if (!data.length) return;
  const color = cssVar("--series-1"), grid = cssVar("--grid"), text2 = cssVar("--text-secondary");
  let xmin = data[0].x, xmax = data[data.length - 1].x;
  if (xmax - xmin < 3600e3) { xmin -= 1800e3; xmax += 1800e3; }
  if (chart) {
    chart.data.datasets[0].data = data;
    chart.options.scales.x.min = xmin; chart.options.scales.x.max = xmax;
    chart.update("none");
    return;
  }
  chart = new Chart($("ch-equity"), {
    type: "line",
    data: { datasets: [{ label: "Equity", data, borderColor: color, backgroundColor: color, borderWidth: 2,
                         pointRadius: data.length < 3 ? 4 : 0, pointHoverRadius: 5, tension: 0 }] },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      plugins: { legend: { display: false },
        tooltip: { callbacks: { title: i => fmtTime(new Date(i[0].parsed.x).toISOString()), label: c => " Equity: " + money(c.parsed.y) } } },
      scales: {
        x: { type: "linear", min: xmin, max: xmax, grid: { color: grid }, border: { display: false },
             ticks: { color: text2, maxTicksLimit: 5, callback: v => fmtTime(new Date(v).toISOString()) } },
        y: { grid: { color: grid }, border: { display: false }, ticks: { color: text2, callback: v => "$" + v } },
      },
    },
  });
}

async function refresh() {
  try {
    const r = await fetch("/api/trading/state");
    render(await r.json());
    $("pulse").style.background = cssVar("--good");
  } catch (e) {
    $("pulse").style.background = cssVar("--bad");
  }
}

document.addEventListener("click", async ev => {
  const t = ev.target;
  if (t.id === "auto-btn") {
    const on = !(last && last.settings.auto);
    if (on && last.settings.mode === "live" && !confirm("Turn ON automatic REAL-MONEY trading on Kalshi?")) return;
    const r = await fetch("/trading/auto", { method: "POST", body: new URLSearchParams({ on: on ? "1" : "0" }) });
    if (!r.ok) alert((await r.json()).error);
  } else if (t.id === "kill-btn") {
    const r = await post("/trading/kill");
    if (!r.ok) alert("Kill switch error: " + r.error); else if (r.cancelled) alert(`Cancelled ${r.cancelled} resting orders.`);
  } else if (t.id === "resume-btn") {
    await post("/trading/resume");
  } else if (t.id === "scan-btn") {
    await post("/trading/scan");
    setTimeout(refresh, 4000);
  } else if (t.dataset.trade) {
    const mode = last.settings.mode.toUpperCase();
    if (!confirm(`${mode}: buy ${t.dataset.side} on "${t.dataset.desc}" for about $${Number(t.dataset.cost || 0).toFixed(2)}?`)) return;
    const r = await post("/trading/order", { ticker: t.dataset.trade, side: t.dataset.side });
    alert(r.ok ? `Order ${r.order.status}: ${r.order.fill_count ?? 0} filled` : "Not placed: " + r.error);
  } else if (t.dataset.cancel) {
    const r = await post("/trading/cancel", { order_id: t.dataset.cancel, ticker: t.dataset.ticker });
    if (!r.ok) alert(r.error);
  } else return;
  refresh();
});
$("only-pos").addEventListener("change", () => last && render(last));
$("only-ok").addEventListener("change", () => last && render(last));
refresh();
setInterval(refresh, 5000);

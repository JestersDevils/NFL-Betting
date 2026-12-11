// Strategy results page: pick a strategy, see its live prices (EV table), positions, results and orders.
// Helpers and ladder charts: tradecommon.js
let last = null, res = null, current = (location.hash.match(/s=([\w]+)/) || [])[1] || "all", SNAME = {}, SINFO = {}, pnlChart = null;

function tile(label, value, note, c) {
  return `<div class="tile"><div class="label">${label}</div><div class="value ${c || ""}">${value}</div><div class="note">${note || ""}</div></div>`;
}

function renderTabs() {
  const items = [{ id: "all", name: "All strategies", enabled: true }, ...last.strategies];
  $("strat-tabs").innerHTML = items.map(x => `<button class="tab ${x.id === current ? "active" : ""}" data-strat="${x.id}">${esc(x.name)}${x.id === "all" ? "" : x.enabled ? ' <span class="badge good">on</span>' : ' <span class="badge neutral">off</span>'}</button>`).join("");
}

function renderSummary() {
  const s = last.settings, info = SINFO[current], opps = last.opportunities.filter(o => current === "all" || o.strategy === current);
  const st = res ? res.stats : {};
  $("strat-title").textContent = current === "all" ? "All strategies" : (info ? info.name : current);
  $("strat-sub").innerHTML = current === "all" ? "Every enabled strategy combined." :
    `${info && info.enabled ? '<span class="badge good">on</span>' : '<span class="badge neutral">off</span>'} ${esc(res && res.summary || "")}
     <a href="/tuning#s-${current}">Tune it</a> · <a href="/help/settings#strategy-${current}" target="_blank" rel="noopener">explain its settings</a>`;
  const paper = s.mode === "paper";
  $("strat-tiles").innerHTML =
    tile("Prices now", opps.length, `${opps.filter(o => o.ok).length} tradeable · ${opps.filter(o => o.ev > 0).length} positive EV`) +
    tile("Orders", st.orders ?? 0, `${st.filled ?? 0} filled · mode ${s.mode.toUpperCase()}`) +
    tile("CLV vs Kalshi close", st.clv_n ? (st.clv * 100).toFixed(1) + "¢" : "–", st.clv_n ? `beat the close ${pct(st.clv_pos)} of ${st.clv_n}` : "after kickoff of filled trades", cls(st.clv)) +
    tile("Open positions", res ? res.open.length : "–", res && res.open.length ? `unrealised ${smoney(res.open.reduce((a, p) => a + p.pnl, 0))}` : "") +
    (paper ? tile("Closed P&L", st.closed ? smoney(st.pnl) : "–", st.closed ? `${st.closed} closed · ROI ${pct(st.roi)}` : "no closed paper trades yet", cls(st.pnl))
           : tile("Closed P&L", "–", "per-strategy closed P&L is tracked in paper mode; use CLV in demo/live"));
}

function renderOpen() {
  const rows = res ? res.open : [];
  $("open-table").innerHTML = `<tr><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Cost</th><th class="num">Value</th><th>Expected at entry</th><th class="num">Unreal. P&L</th><th class="num">Total P&L</th></tr>` +
    (rows.length ? rows.map(x => `<tr><td>${x.game_id ? `<a class="game-link" data-game="${esc(x.game_id)}">${esc(x.description || x.ticker)}</a>` : esc(x.description || x.ticker)}<br><span class="muted small">${esc(x.ticker)}</span></td>
      <td>${x.side}</td><td class="num">${Number(x.count).toFixed(0)}</td><td class="num">${money(x.cost)}</td><td class="num">${money(x.value)}</td>
      <td class="small">${x.entry ? `p ${pct(x.entry.p)} @ ${cents(x.entry.price)} · EV ${(x.entry.ev * 100).toFixed(1)}% · exp ${smoney(x.entry.exp_pnl)}<br><span class="muted">${esc(x.entry.why || "")}</span>` : "–"}</td>
      <td class="num ${cls(x.pnl)}">${smoney(x.pnl)}</td><td class="num ${cls(x.total_pnl)}">${smoney(x.total_pnl)}</td></tr>`).join("")
      : `<tr><td colspan="8" class="muted">No open positions opened by ${current === "all" ? "any strategy" : "this strategy"}.</td></tr>`);
}

function renderClosed() {
  const rows = res ? res.closed : [];
  $("closed-card").style.display = last.settings.mode === "paper" ? "" : "none";
  $("closed-table").innerHTML = `<tr><th>Closed</th><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Paid</th><th class="num">Received</th><th class="num">P&L</th><th class="num">Return</th>${current === "all" ? "<th>Strategy</th>" : ""}</tr>` +
    (rows.length ? rows.map(x => { const paid = x.cost + x.fees, pl = x.payout - paid;
      return `<tr><td class="small">${fmtTime(x.settled_at)}</td><td>${esc(x.description)}</td><td>${x.side}</td><td class="num">${x.count}</td>
        <td class="num">${money(paid)}</td><td class="num">${money(x.payout)}</td><td class="num ${cls(pl)}">${smoney(pl)}</td><td class="num ${cls(pl)}">${paid ? (pl >= 0 ? "+" : "−") + Math.abs(pl / paid * 100).toFixed(1) + "%" : "–"}</td>
        ${current === "all" ? `<td class="small">${esc(SNAME[x.strategy || "ev_model"] || x.strategy)}</td>` : ""}</tr>`; }).join("")
      : `<tr><td colspan="9" class="muted">No closed or settled paper trades yet.</td></tr>`);
  renderPnlChart(rows);
}

function renderPnlChart(rows) {
  const pts = [...rows].reverse().reduce((acc, x) => { const prev = acc.length ? acc[acc.length - 1].y : 0;
    acc.push({ x: Date.parse(x.settled_at), y: prev + (x.payout - x.cost - x.fees), label: x.description }); return acc; }, []);
  $("pnl-box").style.display = pts.length ? "" : "none";
  if (!pts.length) return;
  const color = cssVar("--series-1"), grid = cssVar("--grid"), text2 = cssVar("--text-secondary");
  if (pnlChart) pnlChart.destroy();
  pnlChart = new Chart($("ch-pnl"), {
    type: "line",
    data: { datasets: [{ data: pts, borderColor: color, backgroundColor: color, borderWidth: 2, stepped: true,
                         pointRadius: pts.length < 30 ? 3 : 0, pointHoverRadius: 5 }] },
    options: { responsive: true, maintainAspectRatio: false, animation: false,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      plugins: { legend: { display: false }, tooltip: { callbacks: {
        title: i => fmtTime(new Date(i[0].parsed.x).toISOString()), label: c => ` ${c.raw.label}: total ${smoney(c.parsed.y)}` } } },
      scales: { x: { type: "linear", grid: { color: grid }, border: { display: false },
                     ticks: { color: text2, maxTicksLimit: 6, callback: v => fmtTime(new Date(v).toISOString()) } },
                y: { grid: { color: grid }, border: { display: false }, ticks: { color: text2, callback: v => "$" + v } } } },
  });
}

function renderOrders() {
  const rows = res ? res.orders : [];
  $("orders-table").innerHTML = `<tr><th>Time</th><th>Source</th><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Price</th><th class="num">p</th><th class="num">EV</th><th>Status</th><th class="num">Filled</th><th class="num">CLV</th><th>Reason</th></tr>` +
    (rows.length ? rows.map(o => `<tr><td class="small">${fmtTime(o.ts)}</td><td class="small">${esc(o.source)}${current === "all" ? `<br><span class="muted">${esc(SNAME[o.strategy] || o.strategy || "")}</span>` : ""}${o.order_type === "make" ? '<br><span class="muted">maker</span>' : ""}</td>
      <td>${esc(o.description)}<br><span class="muted small">${esc(o.ticker)}</span></td><td>${esc(o.side)}</td><td class="num">${o.count}</td>
      <td class="num">${cents(o.price)}</td><td class="num">${pct(o.model_p)}</td><td class="num">${o.ev != null ? o.ev.toFixed(3) : ""}</td>
      <td><span class="badge ${o.status === "filled" ? "good" : ["partial", "resting"].includes(o.status) ? "warn" : ["unfilled", "cancelled", "done"].includes(o.status) ? "neutral" : "bad"}">${esc(o.status)}</span></td>
      <td class="num">${o.fill_count ?? ""}</td><td class="num ${cls(o.clv)}">${o.clv != null ? (o.clv * 100).toFixed(1) + "¢" : ""}</td><td class="small wrap">${esc(o.why || o.error || "")}</td></tr>`).join("")
      : `<tr><td colspan="12" class="muted">No orders from ${current === "all" ? "any strategy" : "this strategy"} in this mode.</td></tr>`);
}

function renderAll() {
  if (!last) return;
  renderTabs(); renderSummary(); renderOpps(); renderOpen(); renderClosed(); renderOrders();
}

async function loadState() {
  try {
    last = await (await fetch("/api/trading/state")).json();
    SNAME = Object.fromEntries(last.strategies.map(x => [x.id, x.name]));
    SINFO = Object.fromEntries(last.strategies.map(x => [x.id, x]));
    const sel = $("game-filter"), cur = sel.value;
    const games = [...new Map(last.opportunities.map(o => [o.game_id, o])).values()].sort((a, b) => a.kickoff.localeCompare(b.kickoff));
    const opts = `<option value="">All games</option>` + games.map(o => `<option value="${esc(o.game_id)}">${esc(o.matchup)} · ${fmtTime(o.kickoff)}</option>`).join("");
    if (sel.dataset.opts !== opts) { sel.innerHTML = opts; sel.dataset.opts = opts; sel.value = cur; }
    $("mode-note").textContent = `Mode ${last.settings.mode.toUpperCase()} · auto-trading ${last.settings.auto ? "ON" : "OFF"}` + (last.last_cycle ? ` · last scan ${fmtTime(last.last_cycle.ts)}` : "");
  } catch (e) { /* keep the last good state */ }
}

async function loadResults() {
  try { res = await (await fetch("/api/trading/strategy/" + encodeURIComponent(current))).json(); } catch (e) { res = null; }
}

async function refresh(full = true) {
  await Promise.all([loadState(), full ? loadResults() : Promise.resolve()]);
  renderAll();
}

// ---- expected-value table: every contract, sortable -------------------------------------------
const COLS = [
  ["matchup", "Game"], ["kickoff", "Kickoff"], ["description", "Contract"], ["strategy", "Strategy"], ["side", "Buy"], ["price", "Price", 1],
  ["p", "p", 1], ["book_p", "Books", 1], ["poly_p", "Poly", 1], ["edge", "Edge", 1], ["ev", "EV / $1", 1], ["cost", "Order", 1], ["ok", "Status"],
];
let sortKey = "ev", sortDir = -1;   // highest EV first

function renderOpps() {
  if (!last) return;
  const onlyPos = $("only-pos").checked, onlyOk = $("only-ok").checked;
  const gf = $("game-filter").value, kf = $("kind-filter").value, sf = current === "all" ? "" : current;
  const rows = last.opportunities.filter(o => (!onlyPos || o.ev > 0) && (!onlyOk || o.ok) &&
                                              (!gf || o.game_id === gf) && (!kf || o.kind === kf) && (!sf || o.strategy === sf));
  rows.sort((a, b) => {
    let x = a[sortKey], y = b[sortKey];
    if (typeof x === "boolean") { x = +x; y = +y; }
    if (typeof x === "string") return sortDir * x.localeCompare(y);
    return sortDir * ((x ?? -Infinity) - (y ?? -Infinity)) || (b.ev - a.ev);
  });
  let h = "<tr>" + COLS.map(([k, label, num]) =>
    `<th class="sortable ${num ? "num" : ""} ${k === sortKey ? "sorted" : ""}" data-sort="${k}" data-arrow="${sortDir < 0 ? "▼" : "▲"}">${label}</th>`).join("") + "<th></th></tr>";
  const MAX = 200;
  for (const o of rows.slice(0, MAX)) {
    h += `<tr><td><a class="game-link" data-game="${esc(o.game_id)}">${esc(o.matchup)}</a></td><td class="muted small">${fmtTime(o.kickoff)}</td>
      <td>${esc(o.description)}<br><span class="muted small">${esc(o.ticker)}</span></td>
      <td class="small" title="${esc(o.why)}">${esc(SNAME[o.strategy] || o.strategy)}${o.order === "make" ? ' <span class="badge neutral">maker</span>' : ""}<br><span class="muted">${esc(o.why)}</span></td><td><b>${o.side}</b></td>
      <td class="num">${cents(o.price)}</td><td class="num">${pct(o.p)}</td><td class="num muted">${pct(o.book_p)}</td><td class="num muted">${pct(o.poly_p)}</td><td class="num ${cls(o.edge)}">${(o.edge * 100).toFixed(1)}¢</td>
      <td class="num ${cls(o.ev)}">${o.ev >= 0 ? "+" : ""}${o.ev.toFixed(3)}</td>
      <td class="num">${o.ok ? `${o.count} × ${cents(o.price)}<br><span class="muted small">${money(o.cost)}</span>` : ""}</td>
      <td>${o.ok ? '<span class="badge good">ready</span>' : `<span class="blocked">${esc(o.reason)}</span>`}</td>
      <td>${o.ok ? `<button class="small" data-trade="${esc(o.ticker)}" data-side="${o.side}" data-strategy="${esc(o.strategy)}" data-make="${o.order === "make" ? 1 : ""}" data-desc="${esc(o.description)}" data-cost="${o.cost}">${o.order === "make" ? "Place" : "Trade"}</button>` : ""}</td></tr>`;
  }
  if (!rows.length) h += `<tr><td colspan="14" class="muted">${current !== "all" && !(SINFO[current] || {}).enabled ? "This strategy is off, so it has no prices. Switch it on on the Tuning page." : "No contracts match. The first scan runs at startup and then every cycle."}</td></tr>`;
  $("opp-table").innerHTML = h;
  $("opp-count").textContent = `${rows.length} of ${last.opportunities.filter(o => !sf || o.strategy === sf).length} prices` + (rows.length > MAX ? ` (showing top ${MAX}; filter to see more)` : "");
}


document.addEventListener("click", async ev => {
  const t = ev.target.closest("[data-strat],[data-sort],[data-game],[data-trade],#game-close") || ev.target;
  if (t.dataset.strat) {
    current = t.dataset.strat;
    history.replaceState(null, "", "#s=" + current);
    renderAll(); await loadResults(); renderAll(); return;
  } else if (t.dataset.sort) {
    if (sortKey === t.dataset.sort) sortDir = -sortDir; else { sortKey = t.dataset.sort; sortDir = -1; }
    renderOpps(); return;
  } else if (t.dataset.game) {
    showGame(t.dataset.game, gid => { $("game-filter").value = gid; renderOpps(); }); return;
  } else if (t.id === "game-close") {
    hideGame(); history.replaceState(null, "", "#s=" + current); $("game-filter").value = ""; renderOpps(); return;
  } else if (t.dataset.trade) {
    const mode = last.settings.mode.toUpperCase();
    const verb = t.dataset.make ? "rest a limit order to buy" : "buy";
    if (!confirm(`${mode}: ${verb} ${t.dataset.side} on "${t.dataset.desc}" for about $${Number(t.dataset.cost || 0).toFixed(2)}?`)) return;
    const r = await post("/trading/order", { ticker: t.dataset.trade, side: t.dataset.side, strategy: t.dataset.strategy });
    alert(r.ok ? `Order ${r.order.status}: ${r.order.fill_count ?? 0} filled` : "Not placed: " + r.error);
    refresh();
  }
});
for (const id of ["only-pos", "only-ok", "kind-filter"]) $(id).addEventListener("change", renderOpps);
$("game-filter").addEventListener("change", e => e.target.value ? showGame(e.target.value, () => renderOpps()) : $("game-close").click());
refresh();
setInterval(() => refresh(false), 10000);   // prices every 10 s
setInterval(loadResults, 30000);           // orders / results every 30 s

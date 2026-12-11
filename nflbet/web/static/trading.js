// Live trading screen: polls /api/trading/state every 10 s and re-renders.
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const money = v => (v === null || v === undefined) ? "–" : (v < 0 ? "−$" : "$") + Math.abs(v).toFixed(2);
const smoney = v => (v === null || v === undefined) ? "–" : (v >= 0 ? "+" : "−") + "$" + Math.abs(v).toFixed(2);
const pct = v => (v === null || v === undefined) ? "–" : (v * 100).toFixed(1) + "%";
const cents = v => (v === null || v === undefined) ? "–" : (v * 100).toFixed(0) + "¢";
const cls = v => v > 0 ? "ev-pos" : v < 0 ? "" : "muted";
const fmtTime = iso => new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
function cssVar(n) { return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); }

let chart = null, formFilled = false, last = null, SNAME = {};
const openPos = new Set();   // positions whose entry details are expanded
const openExit = new Set();  // positions whose exit-rule editor is open

// ---- take profit / stop loss -----------------------------------------------------------------
const EXIT_UNIT = { pct: "%", cents: "¢", price: "¢ price" };
function legText(leg, r) {
  const [t, v, src] = r;
  if (t === "off") return `<span class="muted">${leg} off</span>`;
  const sign = t === "price" ? (leg === "TP" ? "≥ " : "≤ ") : (leg === "TP" ? "+" : "−");
  return `${leg} ${sign}${Number(v).toFixed(t === "pct" ? 1 : 0).replace(/\.0$/, "")}${EXIT_UNIT[t]}${src === "global" ? ' <span class="muted">(global)</span>' : ""}`;
}
function exitText(x) {
  const e = x.exit;
  if (!e) return "–";
  const pend = ["tp", "sl"].filter(l => e.pending && e.pending[l]).map(l => `${l.toUpperCase()} triggered, confirming`);
  return `${legText("TP", e.tp)}<br>${legText("SL", e.sl)}` + (pend.length ? `<br><span class="badge warn">${pend.join(", ")}</span>` : "");
}
function exitEditor(x, key) {
  const e = x.exit, sel = (leg, r) => {
    const t = r[2] === "global" ? "global" : r[0];
    const opts = [["global", "Use global"], ["off", "Off"], ["pct", leg === "tp" ? "% profit" : "% loss"],
                  ["cents", leg === "tp" ? "¢ rise" : "¢ drop"], ["price", leg === "tp" ? "price ≥ (¢)" : "price ≤ (¢)"]];
    return `<select data-leg="${leg}_type">${opts.map(([v, l]) => `<option value="${v}" ${v === t ? "selected" : ""}>${l}</option>`).join("")}</select>
      <input data-leg="${leg}_value" type="number" step="0.5" min="0" style="width:80px" value="${r[2] === "global" ? "" : (r[1] ?? "")}">`;
  };
  const entry = x.count ? (x.cost / x.count) : null;
  return `<tr class="entry-detail"><td colspan="12"><div class="small exit-edit" data-key="${esc(key)}" style="display:flex; flex-wrap:wrap; gap:14px; align-items:end; padding:4px 0 8px">
    <label>Take profit ${sel("tp", e.tp)}</label><label>Stop loss ${sel("sl", e.sl)}</label>
    <button class="small" data-exitsave="${esc(key)}">Save for this position</button>
    <span class="muted">Now: bid ${cents(e.mark)} · avg entry ${cents(entry)} · ${e.pct != null ? (e.pct >= 0 ? "+" : "−") + Math.abs(e.pct).toFixed(1) + "% after the exit fee" : "no bid"}. "Use global" follows the rule in Limits.</span>
  </div></td></tr>`;
}

const CSRF = document.querySelector('meta[name="csrf-token"]').content;
async function post(url, body, json = true) {
  const opts = { method: "POST", headers: { "X-CSRF-Token": CSRF } };
  if (body) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  const r = await fetch(url, opts);
  return json ? r.json() : r;
}

function render(st) {
  last = st;
  const s = st.settings, p = st.portfolio;
  SNAME = Object.fromEntries(st.strategies.map(x => [x.id, x.name]));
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
  $("mode-summary").textContent = s.mode.toUpperCase() + (s.auto ? " · auto ON" : " · auto OFF");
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
  $("t-equity-note").textContent = s.mode === "paper" ? `bankroll ${money(s.paper_bankroll)}` : "cash + positions at last price, as Kalshi values them";
  $("t-cash").textContent = money(p.cash);
  $("t-exp").textContent = money(p.exposure);
  $("t-exp-note").textContent = `limit ${money(s.max_total)} · ${money(s.max_per_game)}/game`;
  $("t-day").innerHTML = `<span class="${cls(st.day_pnl)}">${smoney(st.day_pnl)}</span>`;
  $("t-day-note").textContent = `stop at −$${Number(s.daily_loss_limit).toFixed(2)}`;
  $("t-npos").textContent = p.positions.length;
  $("t-real").textContent = p.realized !== null && p.realized !== undefined ? `realized ${smoney(p.realized)}` : "";

  // positions, with what was expected when each was opened
  let h = `<tr><th>Contract</th><th>Side</th><th class="num">Qty</th>
    <th class="num" title="Cost basis of the contracts held now (all contracts, not per contract)">Cost</th>
    <th class="num" title="Whole position at the last traded price: the price Kalshi uses for portfolio value. Below: the bid, what selling now would get">Value</th>
    <th title="Expected at entry: the strategy's win probability for the side bought, the average price paid and expected profit per $1">Expected at entry</th>
    <th class="num" title="Model probability for the side held, now">Model p now</th>
    <th class="num" title="Expected profit in $ when the position was opened (count × p − cost − fees)">Exp. P&L</th>
    <th class="num" title="Value − cost for the whole position: the P&L Kalshi shows for an open position">Unreal. P&L</th>
    <th class="num" title="Unrealised + realised on contracts already sold in this market − every fee paid in it">Total P&L</th>
    <th title="Automatic take-profit / stop-loss for this position. 'global' = the rule in Limits">Exits</th><th></th></tr>`;
  for (const x of p.positions) {
    const e = x.entry, key = x.ticker + "|" + x.side, open = openPos.has(key);
    const drift = (e && x.model_p != null) ? x.model_p - e.p : null;
    h += `<tr><td>${x.game_id ? `<a class="game-link" data-game="${esc(x.game_id)}">${esc(x.description || x.ticker)}</a>` : esc(x.description || x.ticker)}<br><span class="muted small">${esc(x.ticker)}</span></td><td>${x.side}</td>
      <td class="num">${Number(x.count).toFixed(0)}</td><td class="num">${money(x.cost)}</td>
      <td class="num">${money(x.value)}<br><span class="small muted">${x.value_px != null ? "@ " + cents(x.value_px) : ""}${x.mark != null ? " · bid " + cents(x.mark) : ""}</span></td>
      <td class="small">${e ? `p <b>${pct(e.p)}</b> @ ${cents(e.price)} · EV <span class="${cls(e.ev)}">${e.ev != null ? (e.ev >= 0 ? "+" : "") + (e.ev * 100).toFixed(1) + "%" : "–"}</span><br>
        <span class="muted">${esc(e.strategies.map(k => SNAME[k] || k).join(", "))} · ${fmtTime(e.ts)}</span>
        <a class="game-link" data-entry="${esc(key)}">${open ? "hide" : "details"}</a>` : `<span class="muted">opened outside the app</span>`}</td>
      <td class="num">${pct(x.model_p)}${drift != null ? `<br><span class="small ${cls(drift)}">${drift >= 0 ? "+" : "−"}${Math.abs(drift * 100).toFixed(1)} pts</span>` : ""}</td>
      <td class="num ${e ? cls(e.exp_pnl) : ""}">${e ? smoney(e.exp_pnl) : "–"}</td>
      <td class="num ${cls(x.pnl)}">${smoney(x.pnl)}${x.exit && x.exit.pct != null ? `<br><span class="small muted">${x.exit.pct >= 0 ? "+" : "−"}${Math.abs(x.exit.pct).toFixed(1)}% at bid</span>` : ""}</td>
      <td class="num ${cls(x.total_pnl)}" title="unrealised ${smoney(x.pnl)} + realised ${smoney(x.realized || 0)} − fees ${money(x.fees || 0)}">${smoney(x.total_pnl)}<br><span class="small muted">${x.realized ? "realised " + smoney(x.realized) + " · " : ""}fees ${money(x.fees || 0)}</span></td>
      <td class="small">${exitText(x)}<br><a class="game-link" data-exitedit="${esc(key)}">${openExit.has(key) ? "cancel" : "exits"}</a></td>
      <td><button class="secondary small" data-close="${esc(x.ticker)}" data-side="${x.side}" data-desc="${esc(x.description || x.ticker)}">Close</button></td></tr>`;
    if (openExit.has(key)) h += exitEditor(x, key);
    if (e && open) {
      const names = Object.keys(st.signal_names).filter(k => e.signals[k] != null || (x.signals_now || {})[k] != null);
      h += `<tr class="entry-detail"><td colspan="12"><div class="small" style="padding:4px 0 8px">
        <div><b>Reason at entry:</b> ${esc(e.why || "–")}</div>
        <div class="muted">${e.orders} fill${e.orders > 1 ? "s" : ""} · ${Number(e.count).toFixed(0)} contracts · avg ${cents(e.price)} · edge ${(e.edge * 100).toFixed(1)}¢/contract after fees${e.mid != null ? ` · Kalshi YES mid then ${cents(e.mid)}` : ""}</div>
        ${names.length ? `<table style="margin-top:6px; width:auto"><tr><th>Signal (side held)</th><th class="num">At entry</th><th class="num">Now</th><th class="num">Change</th></tr>` +
          names.map(k => { const a = e.signals[k], n = (x.signals_now || {})[k], d = (a != null && n != null) ? n - a : null;
            return `<tr><td>${esc(st.signal_names[k])}</td><td class="num">${pct(a)}</td><td class="num">${pct(n)}</td>
              <td class="num ${d != null ? cls(d) : ""}">${d != null ? (d >= 0 ? "+" : "−") + Math.abs(d * 100).toFixed(1) + " pts" : "–"}</td></tr>`; }).join("") +
          `<tr><td>Price (cost of side)</td><td class="num">${cents(e.price)}</td><td class="num">${cents(x.mark)}</td><td class="num">${(x.mark != null) ? ((x.mark - e.price >= 0 ? "+" : "−") + Math.abs((x.mark - e.price) * 100).toFixed(0) + "¢") : "–"}</td></tr></table>`
          : `<div class="muted">No signal snapshot for this order (placed before snapshots were recorded).</div>`}
      </div></td></tr>`;
    }
  }
  if (!p.positions.length) h += `<tr><td colspan="12" class="muted">No open positions.</td></tr>`;
  else if (p.totals) {
    const T = p.totals;
    h += `<tr class="totals"><td colspan="3"><b>All open positions</b></td><td class="num"><b>${money(T.cost)}</b></td><td class="num"><b>${money(T.value)}</b></td>
      <td colspan="3"></td><td class="num ${cls(T.pnl)}"><b>${smoney(T.pnl)}</b></td>
      <td class="num ${cls(T.total_pnl)}"><b>${smoney(T.total_pnl)}</b><br><span class="small muted">${T.realized ? "realised " + smoney(T.realized) + " · " : ""}fees ${money(T.fees)}</span></td><td colspan="2"></td></tr>`;
  }
  // don't wipe an exit editor the user is typing in; the next refresh after they finish will redraw
  if (!$("pos-table").contains(document.activeElement) || !openExit.size) $("pos-table").innerHTML = h;
  $("close-all-btn").disabled = !p.positions.length;

  // resting
  $("resting-box").style.display = st.resting.length ? "" : "none";
  $("rest-table").innerHTML = `<tr><th>Contract</th><th>Buy</th><th class="num">Price</th><th class="num">Qty</th><th>Strategy</th><th>Placed</th><th></th></tr>` +
    st.resting.map(o => `<tr><td>${esc(o.description)}<br><span class="muted small">${esc(o.ticker)}</span></td><td>${esc(o.side)}</td><td class="num">${cents(o.price)}</td>
      <td class="num">${Number(o.count).toFixed(0)}</td><td class="small">${esc(SNAME[o.strategy] || o.strategy)}</td><td class="small">${o.ts ? fmtTime(o.ts) : ""}</td>
      <td><button class="secondary small" data-cancel="${esc(o.order_id)}" data-ticker="${esc(o.ticker)}">Cancel</button></td></tr>`).join("");

  // strategies summary
  $("strat-table").innerHTML = `<tr><th>Strategy</th><th>Status</th><th class="num">Candidates now</th><th class="num">Tradeable</th><th class="num">Orders</th><th class="num">Filled</th><th class="num" title="Closing-line value: Kalshi mid at kickoff minus price paid, average per contract">CLV vs Kalshi close</th><th class="num" title="Sportsbook probability at kickoff minus price paid">CLV vs books</th><th class="num">Beat close</th>` +
    (s.mode === "paper" ? `<th class="num">Open</th><th class="num">Closed</th><th class="num">P&L</th><th class="num">ROI</th>` : "") + `</tr>` +
    st.strategies.map(x => { const k = st.strategy_stats[x.id] || {}; const c = st.opportunities.filter(o => o.strategy === x.id);
      const e = st.strategy_errors[x.id];
      return `<tr><td>${esc(x.name)}</td><td>${x.enabled ? '<span class="badge good">on</span>' : '<span class="badge neutral">off</span>'}${e ? ` <span class="badge bad" title="${esc(e)}">error</span>` : ""}</td>
        <td class="num">${x.enabled ? c.length : "–"}</td><td class="num">${x.enabled ? c.filter(o => o.ok).length : "–"}</td>
        <td class="num">${k.orders ?? 0}</td><td class="num">${k.filled ?? 0}</td>
        <td class="num ${cls(k.clv)}">${k.clv_n ? (k.clv * 100).toFixed(1) + "¢" : "–"}</td><td class="num ${cls(k.clv_book)}">${k.clv_book != null ? (k.clv_book * 100).toFixed(1) + "¢" : "–"}</td>
        <td class="num">${k.clv_n ? pct(k.clv_pos) + ` <span class="muted small">n=${k.clv_n}</span>` : "–"}</td>` +
        (s.mode === "paper" ? `<td class="num">${k.open ?? 0}</td><td class="num">${k.closed ?? 0}</td><td class="num ${cls(k.pnl)}">${k.closed ? smoney(k.pnl) : "–"}</td><td class="num">${k.roi != null ? pct(k.roi) : "–"}</td>` : "") + `</tr>`; }).join("");
  const sf = $("strat-filter"), scur = sf.value;
  const sopts = `<option value="">All</option>` + st.strategies.filter(x => x.enabled).map(x => `<option value="${x.id}">${esc(x.name)}</option>`).join("");
  if (sf.dataset.opts !== sopts) { sf.innerHTML = sopts; sf.dataset.opts = sopts; sf.value = scur; }

  // game filter options
  const sel = $("game-filter"), cur = sel.value;
  const games = [...new Map(st.opportunities.map(o => [o.game_id, o])).values()].sort((a, b) => a.kickoff.localeCompare(b.kickoff));
  const opts = `<option value="">All games</option>` + games.map(o => `<option value="${esc(o.game_id)}">${esc(o.matchup)} · ${fmtTime(o.kickoff)}</option>`).join("");
  if (sel.dataset.opts !== opts) { sel.innerHTML = opts; sel.dataset.opts = opts; sel.value = cur; }
  renderOpps();

  // order log
  $("log-table").innerHTML = `<tr><th>Time</th><th>Mode</th><th>Source</th><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Price</th><th class="num">EV</th><th>Status</th><th class="num">Filled</th><th class="num">Fees</th><th class="num" title="Closing-line value: Kalshi mid of the bought side at kickoff minus price paid">CLV</th><th>Error</th></tr>` +
    (st.orders.length ? st.orders.map(o => `<tr><td class="small">${fmtTime(o.ts)}</td><td>${esc(o.mode)}</td><td>${esc(o.source)}<br><span class="muted small">${esc(SNAME[o.strategy] || "")}${o.order_type === "make" ? " · maker" : ""}</span></td>
      <td>${esc(o.description)}<br><span class="muted small">${esc(o.ticker)}</span></td><td>${esc(o.side)}</td><td class="num">${o.count}</td>
      <td class="num">${cents(o.price)}</td><td class="num">${o.ev?.toFixed(3) ?? ""}</td>
      <td><span class="badge ${o.status === "filled" ? "good" : ["partial", "resting"].includes(o.status) ? "warn" : ["unfilled", "cancelled", "done"].includes(o.status) ? "neutral" : "bad"}">${esc(o.status)}</span></td>
      <td class="num">${o.fill_count ?? ""}</td><td class="num">${o.fees != null ? money(o.fees) : ""}</td><td class="num ${cls(o.clv)}">${o.clv != null ? (o.clv * 100).toFixed(1) + "¢" : ""}</td><td class="wrap small">${esc(o.error || "")}</td></tr>`).join("")
      : `<tr><td colspan="13" class="muted">No orders yet in this mode.</td></tr>`);

  // settled (paper)
  $("settled-card").style.display = st.settled.length ? "" : "none";
  $("settled-table").innerHTML = `<tr><th>Settled</th><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Cost + fees</th><th class="num">Payout</th><th class="num">P&L</th></tr>` +
    st.settled.map(x => { const pl = x.payout - x.cost - x.fees; return `<tr><td class="small">${fmtTime(x.settled_at)}</td><td>${esc(x.description)}</td><td>${x.side}</td>
      <td class="num">${x.count}</td><td class="num">${money(x.cost + x.fees)}</td><td class="num">${money(x.payout)}</td><td class="num ${cls(pl)}">${smoney(pl)}</td></tr>`; }).join("");

  // forms (fill once so polling never overwrites what you're typing)
  if (!formFilled) {
    const f = $("limits-form");
    for (const k of ["stake", "max_per_game", "max_total", "daily_loss_limit", "max_drawdown", "max_positions_per_game", "max_spread", "min_volume", "cutoff_min", "max_stale_min", "paper_bankroll", "kelly_fraction", "sizing", "tp_type", "tp_value", "sl_type", "sl_value", "exit_confirm"])
      f.elements[k].value = s[k];
    f.elements["exit_in_game"].checked = !!s.exit_in_game;
    for (const k of ["game", "spread", "total"]) f.elements["kind_" + k].checked = s.kinds.includes(k);
    formFilled = true;
  }
  renderEquity(st.equity);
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
  const gf = $("game-filter").value, kf = $("kind-filter").value, sf = $("strat-filter").value;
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
  const MAX = 600;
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
  if (!rows.length) h += `<tr><td colspan="14" class="muted">No contracts match. The first scan runs at startup and then every cycle.</td></tr>`;
  $("opp-table").innerHTML = h;
  $("opp-count").textContent = `${rows.length} of ${last.opportunities.length} prices` + (rows.length > MAX ? ` (showing top ${MAX}; filter to see more)` : "");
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

async function showGame(gid) {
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
  $("game-filter").value = gid;
  renderOpps();
  $("game-card").scrollIntoView({ behavior: "smooth", block: "start" });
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
    const r = await fetch("/trading/auto", { method: "POST", headers: { "X-CSRF-Token": CSRF }, body: new URLSearchParams({ on: on ? "1" : "0" }) });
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
    const verb = t.dataset.make ? "rest a limit order to buy" : "buy";
    if (!confirm(`${mode}: ${verb} ${t.dataset.side} on "${t.dataset.desc}" for about $${Number(t.dataset.cost || 0).toFixed(2)}?`)) return;
    const r = await post("/trading/order", { ticker: t.dataset.trade, side: t.dataset.side, strategy: t.dataset.strategy });
    alert(r.ok ? `Order ${r.order.status}: ${r.order.fill_count ?? 0} filled` : "Not placed: " + r.error);
  } else if (t.dataset.exitedit) {
    openExit.has(t.dataset.exitedit) ? openExit.delete(t.dataset.exitedit) : openExit.add(t.dataset.exitedit);
    document.activeElement && document.activeElement.blur(); render(last); return;
  } else if (t.dataset.exitsave) {
    const box = t.closest(".exit-edit"), [ticker, side] = t.dataset.exitsave.split("|"), v = n => box.querySelector(`[data-leg="${n}"]`).value;
    const r = await post("/trading/exit-rule", { ticker, side, tp_type: v("tp_type"), tp_value: v("tp_value"), sl_type: v("sl_type"), sl_value: v("sl_value") });
    if (!r.ok) { alert("Not saved: " + r.error); return; }
    if (r.warning) alert(r.warning);
    openExit.delete(t.dataset.exitsave); t.blur();
  } else if (t.dataset.entry) {
    openPos.has(t.dataset.entry) ? openPos.delete(t.dataset.entry) : openPos.add(t.dataset.entry);
    render(last); return;
  } else if (t.dataset.game) {
    showGame(t.dataset.game); return;
  } else if (t.dataset.sort) {
    if (sortKey === t.dataset.sort) sortDir = -sortDir; else { sortKey = t.dataset.sort; sortDir = -1; }
    renderOpps(); return;
  } else if (t.id === "game-close") {
    $("game-card").style.display = "none"; openGame = null; history.replaceState(null, "", location.pathname); $("game-filter").value = ""; renderOpps(); return;
  } else if (t.id === "close-all-btn") {
    const n = last.portfolio.positions.length, mode = last.settings.mode.toUpperCase();
    if (!confirm(`${mode}: close ALL ${n} open positions now?\n\nAuto-trading will be turned off. Each position is exited at the best bid/ask` +
                 (last.settings.mode === "paper" ? "." : `, accepting up to ${(last.settings.close_slippage * 100).toFixed(0)}¢ worse; anything that can't fill is left open and reported.`))) return;
    const r = await post("/trading/close-all");
    alert(r.ok ? `Closed ${r.closed} of ${r.results.length} positions` + (r.cancelled ? `, cancelled ${r.cancelled} resting orders` : "") +
                 (r.problems.length ? `.\nNot fully closed:\n` + r.problems.map(x => `${x.ticker}: ${x.status} ${x.error || ""}`).join("\n") : ".")
               : "Close-all failed: " + r.error);
  } else if (t.dataset.close) {
    if (!confirm(`${last.settings.mode.toUpperCase()}: close ${t.dataset.side} position "${t.dataset.desc}"?`)) return;
    const r = await post("/trading/close", { ticker: t.dataset.close, side: t.dataset.side });
    alert(r.ok ? `Close order ${r.order.status}` + (r.order.error ? ": " + r.order.error : "") : "Not closed: " + r.error);
  } else if (t.dataset.cancel) {
    const r = await post("/trading/cancel", { order_id: t.dataset.cancel, ticker: t.dataset.ticker });
    if (!r.ok) alert(r.error);
  } else return;
  refresh();
});
for (const id of ["only-pos", "only-ok", "kind-filter", "strat-filter"]) $(id).addEventListener("change", renderOpps);
$("game-filter").addEventListener("change", e => e.target.value ? showGame(e.target.value) : $("game-close").click());
refresh().then(() => {
  const m = location.hash.match(/^#game=(.+)$/);
  if (m) showGame(decodeURIComponent(m[1]));
});
setInterval(refresh, 10000);

// Live trading screen: polls /api/trading/state every 3 s and re-renders. Helpers: tradecommon.js
let chart = null, formFilled = false, last = null, SNAME = {};
const openPos = new Set();   // positions whose entry details are expanded
const openExit = new Set();  // positions whose exit-rule editor is open

// ---- take profit / stop loss -----------------------------------------------------------------
function legText(leg, r) {
  const [t, v, src] = r;
  if (src === "settle") return `<span class="muted">${leg} off (held to settlement)</span>`;
  if (t !== "pct") return `<span class="muted">${leg} off</span>`;
  const tag = src === "global" ? "global" : src === "strategy" ? "strategy" : "";
  return `${leg} ${leg === "TP" ? "+" : "−"}${Number(v).toFixed(1).replace(/\.0$/, "")}%${tag ? ` <span class="muted">(${tag})</span>` : ""}`;
}
function exitText(x) {
  const e = x.exit;
  if (!e) return "–";
  const pend = ["tp", "sl"].filter(l => e.pending && e.pending[l]).map(l => `${l.toUpperCase()} triggered, confirming`);
  return `${legText("TP", e.tp)}<br>${legText("SL", e.sl)}` + (pend.length ? `<br><span class="badge warn">${pend.join(", ")}</span>` : "");
}
function exitEditor(x, key) {
  const e = x.exit, sel = (leg, r) => {
    const t = r[2] === "position" ? r[0] : "global";
    const opts = [["global", "Use strategy / global"], ["off", "Off"], ["pct", leg === "tp" ? "+% return" : "−% return"]];
    return `<select data-leg="${leg}_type">${opts.map(([v, l]) => `<option value="${v}" ${v === t ? "selected" : ""}>${l}</option>`).join("")}</select>
      <input data-leg="${leg}_value" type="number" step="0.5" min="0" style="width:80px" value="${r[2] === "position" ? (r[1] ?? "") : ""}">`;
  };
  return `<tr class="entry-detail"><td colspan="13"><div class="small exit-edit" data-key="${esc(key)}" style="display:flex; flex-wrap:wrap; gap:14px; align-items:end; padding:4px 0 8px">
    <label>Take profit ${sel("tp", e.tp)}</label><label>Stop loss ${sel("sl", e.sl)}</label>
    <button class="small" data-exitsave="${esc(key)}">Save for this position</button>
    <span class="muted">Trade return if closed now: ${e.pct != null ? `<b>${e.pct >= 0 ? "+" : "−"}${Math.abs(e.pct).toFixed(1)}%</b> (${money(e.basis)} paid incl. fees → ${money(e.proceeds)} selling all ${Number(x.count).toFixed(0)} at the ${cents(e.mark)} bid, after the exit fee)` : "no bid to sell into"}. Enter both levels as positive percentages; "Use strategy / global" follows the strategy's own take profit / stop loss (Tuning page), or the rule in Limits when the strategy's is 0.</span>
  </div></td></tr>`;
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
  // total P&L of every open position (unrealised + realised in those markets − fees), and as % of what was paid
  const expTot = p.positions.reduce((a, x) => a + (x.entry ? x.entry.exp_pnl || 0 : 0), 0);
  const T0 = p.totals || {total_pnl: 0, cost: 0, fees: 0}, paid = (T0.cost || 0) + (T0.fees || 0);
  const openPct = paid > 0 ? T0.total_pnl / paid * 100 : null;
  $("t-open").innerHTML = p.positions.length ? `<span class="${cls(T0.total_pnl)}">${smoney(T0.total_pnl)}</span>` +
    (openPct != null ? ` <span class="small ${cls(T0.total_pnl)}">(${openPct >= 0 ? "+" : "−"}${Math.abs(openPct).toFixed(1)}%)</span>` : "") : "–";
  $("t-open-note").textContent = p.positions.length ? `on ${money(paid)} paid incl. fees · expected ${smoney(expTot)}` : "no open positions";

  // positions, with what was expected when each was opened
  let h = `<tr><th>Contract</th><th title="The strategy that opened the position">Strategy</th><th>Side</th><th class="num">Qty</th>
    <th class="num" title="Cost basis of the contracts held now (all contracts, not per contract)">Cost</th>
    <th class="num" title="Whole position at the last traded price: the price Kalshi uses for portfolio value. Below: the bid, what selling now would get">Value</th>
    <th title="Expected at entry: the strategy's win probability for the side bought, the average price paid and expected profit per $1">Expected at entry</th>
    <th class="num" title="Model probability for the side held, now">Model p now</th>
    <th class="num" title="Expected profit in $ for the whole position: contracts held × (entry win probability − all-in cost per contract, fees included)">Exp. P&L</th>
    <th class="num" title="Value − cost for the whole position: the P&L Kalshi shows for an open position">Unreal. P&L</th>
    <th class="num" title="Unrealised + realised on contracts already sold in this market − every fee paid in it">Total P&L</th>
    <th title="Automatic take-profit / stop-loss for this position. 'global' = the rule in Limits">Exits</th><th></th></tr>`;
  for (const x of p.positions) {
    const e = x.entry, key = x.ticker + "|" + x.side, open = openPos.has(key);
    const drift = (e && x.model_p != null) ? x.model_p - e.p : null;
    h += `<tr><td>${x.game_id ? `<a class="game-link" data-game="${esc(x.game_id)}">${esc(x.description || x.ticker)}</a>` : esc(x.description || x.ticker)}<br><span class="muted small">${esc(x.ticker)}</span></td>
      <td class="small">${esc(SNAME[x.strategy] || x.strategy || (e && e.strategies.length ? e.strategies.map(k => SNAME[k] || k).join(", ") : "–"))}</td><td>${x.side}</td>
      <td class="num">${Number(x.count).toFixed(0)}</td><td class="num">${money(x.cost)}</td>
      <td class="num">${money(x.value)}<br><span class="small muted">${x.value_px != null ? "@ " + cents(x.value_px) : ""}${x.mark != null ? " · bid " + cents(x.mark) : ""}</span></td>
      <td class="small">${e ? `p <b>${pct(e.p)}</b> @ ${cents(e.price)} · EV <span class="${cls(e.ev)}">${e.ev != null ? (e.ev >= 0 ? "+" : "") + (e.ev * 100).toFixed(1) + "%" : "–"}</span><br>
        <span class="muted">${esc(e.strategies.map(k => SNAME[k] || k).join(", "))} · ${fmtTime(e.ts)}</span>
        <a class="game-link" data-entry="${esc(key)}">${open ? "hide" : "details"}</a>` : `<span class="muted">opened outside the app</span>`}</td>
      <td class="num">${pct(x.model_p)}${drift != null ? `<br><span class="small ${cls(drift)}">${drift >= 0 ? "+" : "−"}${Math.abs(drift * 100).toFixed(1)} pts</span>` : ""}</td>
      <td class="num ${e ? cls(e.exp_pnl) : ""}">${e ? smoney(e.exp_pnl) + `<br><span class="small muted">${Number(x.count).toFixed(0)} × ${e.edge >= 0 ? "+" : "−"}${Math.abs(e.edge * 100).toFixed(1)}¢</span>` : "–"}</td>
      <td class="num ${cls(x.pnl)}">${smoney(x.pnl)}${x.exit && x.exit.pct != null ? `<br><span class="small muted">${x.exit.pct >= 0 ? "+" : "−"}${Math.abs(x.exit.pct).toFixed(1)}% trade return if closed</span>` : ""}</td>
      <td class="num ${cls(x.total_pnl)}" title="unrealised ${smoney(x.pnl)} + realised ${smoney(x.realized || 0)} − fees ${money(x.fees || 0)}">${smoney(x.total_pnl)}<br><span class="small muted">${x.realized ? "realised " + smoney(x.realized) + " · " : ""}fees ${money(x.fees || 0)}</span></td>
      <td class="small">${exitText(x)}<br><a class="game-link" data-exitedit="${esc(key)}">${openExit.has(key) ? "cancel" : "exits"}</a></td>
      <td><button class="secondary small" data-close="${esc(x.ticker)}" data-side="${x.side}" data-desc="${esc(x.description || x.ticker)}">Close</button></td></tr>`;
    if (openExit.has(key)) h += exitEditor(x, key);
    if (e && open) {
      const names = Object.keys(st.signal_names).filter(k => e.signals[k] != null || (x.signals_now || {})[k] != null);
      h += `<tr class="entry-detail"><td colspan="13"><div class="small" style="padding:4px 0 8px">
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
  if (!p.positions.length) h += `<tr><td colspan="13" class="muted">No open positions.</td></tr>`;
  else if (p.totals) {
    const T = p.totals;
    h += `<tr class="totals"><td colspan="4"><b>All open positions</b></td><td class="num"><b>${money(T.cost)}</b></td><td class="num"><b>${money(T.value)}</b></td>
      <td colspan="2"></td><td class="num ${cls(expTot)}"><b>${smoney(expTot)}</b></td><td class="num ${cls(T.pnl)}"><b>${smoney(T.pnl)}</b></td>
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
  $("strat-table").innerHTML = `<tr><th>Strategy</th><th title="Strategy on/off, then the bet types it may open: moneyline, spread, over/under">On · bet types</th><th class="num">Candidates now</th><th class="num">Tradeable</th><th class="num">Orders</th><th class="num">Filled</th><th class="num" title="Closing-line value: Kalshi mid at kickoff minus price paid, average per contract">CLV vs Kalshi close</th><th class="num" title="Sportsbook probability at kickoff minus price paid">CLV vs books</th><th class="num">Beat close</th>` +
    (s.mode === "paper" ? `<th class="num">Open</th><th class="num">Closed</th><th class="num">P&L</th><th class="num">ROI</th>` : "") + `</tr>` +
    st.strategies.map(x => { const k = st.strategy_stats[x.id] || {}; const c = st.opportunities.filter(o => o.strategy === x.id);
      const e = st.strategy_errors[x.id];
      return `<tr><td><a href="/trading/strategies#s=${x.id}">${esc(x.name)}</a></td><td style="white-space:nowrap"><button class="small ${x.enabled ? "" : "secondary"}" data-strat="${esc(x.id)}" data-key="enabled" data-on="${x.enabled ? 0 : 1}" title="Turn this strategy ${x.enabled ? "off" : "on"}">${x.enabled ? "ON" : "OFF"}</button>
          ${[["game", "ML"], ["spread", "Spread"], ["total", "O/U"]].map(([k, lab]) => { const on = !x.kinds || x.kinds[k] !== false;
            return `<button class="small ${on ? "" : "secondary"}" style="opacity:${x.enabled ? 1 : 0.6}" data-strat="${esc(x.id)}" data-key="kind_${k}" data-on="${on ? 0 : 1}" title="${on ? "Stop" : "Allow"} ${lab === "ML" ? "moneyline" : lab === "O/U" ? "over/under" : "spread"} bets for this strategy">${lab} ${on ? "on" : "off"}</button>`; }).join(" ")}${e ? ` <span class="badge bad" title="${esc(e)}">error</span>` : ""}</td>
        <td class="num">${x.enabled ? c.length : "–"}</td><td class="num">${x.enabled ? c.filter(o => o.ok).length : "–"}</td>
        <td class="num">${k.orders ?? 0}</td><td class="num">${k.filled ?? 0}</td>
        <td class="num ${cls(k.clv)}">${k.clv_n ? (k.clv * 100).toFixed(1) + "¢" : "–"}</td><td class="num ${cls(k.clv_book)}">${k.clv_book != null ? (k.clv_book * 100).toFixed(1) + "¢" : "–"}</td>
        <td class="num">${k.clv_n ? pct(k.clv_pos) + ` <span class="muted small">n=${k.clv_n}</span>` : "–"}</td>` +
        (s.mode === "paper" ? `<td class="num">${k.open ?? 0}</td><td class="num">${k.closed ?? 0}</td><td class="num ${cls(k.pnl)}">${k.closed ? smoney(k.pnl) : "–"}</td><td class="num">${k.roi != null ? pct(k.roi) : "–"}</td>` : "") + `</tr>`; }).join("");
  // order log
  $("log-table").innerHTML = `<tr><th>Time</th><th>Mode</th><th>Source</th><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Price</th><th class="num">EV</th><th>Status</th><th class="num">Filled</th><th class="num">Fees</th><th class="num" title="Closing-line value: Kalshi mid of the bought side at kickoff minus price paid">CLV</th><th class="num" title="Final P/L of the closed trade, fees included. Opening orders show their share (by contracts filled); the order that closed the position shows the whole trade.">P/L</th><th>Note</th></tr>` +
    (st.orders.length ? st.orders.map(o => `<tr><td class="small">${fmtTime(o.ts)}</td><td>${esc(o.mode)}</td><td>${esc(o.source)}<br><span class="muted small">${esc(SNAME[o.strategy] || "")}${o.order_type === "make" ? (o.taker_after ? " · maker-first" : " · maker") : ""}${o.maker_fill ? ` · ${Number(o.maker_fill).toFixed(0)} as maker` : ""}</span></td>
      <td>${esc(o.description)}<br><span class="muted small">${esc(o.ticker)}</span></td><td>${esc(o.side)}</td><td class="num">${o.count}</td>
      <td class="num">${cents(o.price)}</td><td class="num">${o.ev?.toFixed(3) ?? ""}</td>
      <td><span class="badge ${o.status === "filled" ? "good" : ["partial", "resting"].includes(o.status) ? "warn" : ["unfilled", "cancelled", "done"].includes(o.status) ? "neutral" : "bad"}">${esc(o.status)}</span></td>
      <td class="num">${o.fill_count ?? ""}</td><td class="num">${o.fees != null ? money(o.fees) : ""}</td><td class="num ${cls(o.clv)}">${o.clv != null ? (o.clv * 100).toFixed(1) + "¢" : ""}</td>${orderPnl(o)}<td class="wrap small">${esc(o.error || "")}</td></tr>`).join("")
      : `<tr><td colspan="14" class="muted">No orders yet in this mode.</td></tr>`);

  renderClosed(st.closed || []);

  // forms (fill once so polling never overwrites what you're typing)
  if (!formFilled) {
    const f = $("limits-form");
    for (const k of ["stake", "max_per_game", "max_total", "daily_loss_limit", "max_drawdown", "max_positions_per_game", "max_spread", "min_volume", "cutoff_min", "maker_first_sec", "max_stale_min", "paper_bankroll", "kelly_fraction", "sizing", "tp_type", "tp_value", "sl_type", "sl_value", "exit_confirm"])
      f.elements[k].value = s[k];
    f.elements["exit_in_game"].checked = !!s.exit_in_game;
    for (const k of ["game", "spread", "total"]) f.elements["kind_" + k].checked = s.kinds.includes(k);
    formFilled = true;
  }
  renderEquity(st.equity);
}

// ---- closed trades: one row per closed position, P&L for the whole trade, fees included ------------------
const HOW = { "take-profit": "take profit", "stop-loss": "stop loss", "close-all": "close all", close: "closed by hand",
              sold: "sold", "settled won": "settled · won", "settled lost": "settled · lost" };
function howText(h) { return (h || "").split(" + ").map(x => HOW[x] || x).join(" → "); }
function orderPnl(o) {
  if (o.pnl_role === "open") return `<td class="num muted small">open</td>`;
  if (o.pnl == null) return `<td class="num"></td>`;
  const tip = `Trade P/L ${smoney(o.trade_pnl)}${o.trade_how ? " · " + o.trade_how : ""}`;
  return o.pnl_role === "close"
    ? `<td class="num ${cls(o.pnl)}" title="${esc(tip)}"><b>${smoney(o.pnl)}</b><br><span class="muted small">trade</span></td>`
    : `<td class="num ${cls(o.pnl)}" title="${esc(tip)}">${smoney(o.pnl)}${Math.abs(o.pnl - o.trade_pnl) > 0.005 ? `<br><span class="muted small">of ${smoney(o.trade_pnl)}</span>` : ""}</td>`;
}

function renderClosed(rows) {
  const n = rows.length, wins = rows.filter(r => r.pnl > 0).length;
  const tot = rows.reduce((a, r) => a + (r.pnl || 0), 0);
  const paid = rows.reduce((a, r) => a + (r.cost || 0) + (r.fees || 0), 0);
  const fees = rows.reduce((a, r) => a + (r.fees || 0), 0);
  const roi = paid > 0 ? tot / paid * 100 : null;
  const sp = v => v == null ? "–" : `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(1)}%`;
  $("t-closed").innerHTML = n ? `<span class="${cls(tot)}">${smoney(tot)}</span>` + (roi != null ? ` <span class="small ${cls(tot)}">(${sp(roi)})</span>` : "") : "–";
  $("t-closed-note").textContent = n ? `${n} trade${n > 1 ? "s" : ""} · ${wins} won · ${money(paid)} paid incl. fees` : "no closed trades yet";
  $("closed-sub").textContent = n ? `${n} trades · ${wins} won, ${n - wins} lost · P&L per trade, fees included` : "P&L per trade, fees included";
  let h = `<tr><th>Closed</th><th>Contract</th><th>Strategy</th><th>Side</th><th class="num">Qty</th>
    <th class="num" title="Average price paid per contract when the position was opened">Entry</th>
    <th class="num" title="What was paid to open the position (all contracts)">Cost</th>
    <th class="num" title="What came back: sale proceeds or the settlement payout">Proceeds</th>
    <th class="num" title="Every fee paid in the market, opening and closing">Fees</th>
    <th class="num" title="Proceeds − cost − fees, for the whole trade">P&L</th>
    <th class="num" title="P&L ÷ (cost + fees)">Return</th><th>How it closed</th></tr>`;
  h += n ? rows.map(r => `<tr><td class="small">${r.closed ? fmtTime(r.closed) : "–"}${r.opened ? `<br><span class="muted">opened ${fmtTime(r.opened)}</span>` : ""}</td>
      <td>${r.game_id ? `<a class="game-link" data-game="${esc(r.game_id)}">${esc(r.description)}</a>` : esc(r.description)}<br><span class="muted small">${esc(r.ticker)}</span></td>
      <td class="small">${esc(SNAME[r.strategy] || r.strategy || "–")}</td><td>${r.side || "–"}</td>
      <td class="num">${r.count != null ? Number(r.count).toFixed(0) : "–"}</td><td class="num">${r.entry != null ? cents(r.entry) : "–"}</td>
      <td class="num">${r.cost != null ? money(r.cost) : "–"}</td><td class="num">${r.proceeds != null ? money(r.proceeds) : "–"}</td>
      <td class="num">${money(r.fees || 0)}</td><td class="num ${cls(r.pnl)}"><b>${smoney(r.pnl)}</b></td>
      <td class="num ${cls(r.pnl)}">${sp(r.pct != null ? r.pct * 100 : null)}</td><td class="small">${esc(howText(r.how))}</td></tr>`).join("") +
    `<tr class="totals"><td colspan="6"><b>All closed trades</b> <span class="small muted">${n} · ${wins} won</span></td>
      <td class="num"><b>${money(rows.reduce((a, r) => a + (r.cost || 0), 0))}</b></td><td class="num"><b>${money(rows.reduce((a, r) => a + (r.proceeds || 0), 0))}</b></td>
      <td class="num"><b>${money(fees)}</b></td><td class="num ${cls(tot)}"><b>${smoney(tot)}</b></td><td class="num ${cls(tot)}"><b>${sp(roi)}</b></td><td></td></tr>`
    : `<tr><td colspan="12" class="muted">No closed trades in this mode yet.</td></tr>`;
  $("closed-table").innerHTML = h;
}

// ---- minimisable boxes: click a box's title; the choice is remembered in this browser ----------------
const FOLD_KEY = "trading-folds";
function folds() { try { return JSON.parse(localStorage.getItem(FOLD_KEY)) || {}; } catch (e) { return {}; } }
function setFold(el, on, save = true) {
  el.classList.toggle("folded", on);
  const b = el.querySelector(":scope > h2:first-child > .fold-btn");
  if (b) b.textContent = on ? "▸" : "▾";
  if (save) { const f = folds(); f[el.dataset.fold] = on; localStorage.setItem(FOLD_KEY, JSON.stringify(f)); }
  if (!on && el.dataset.fold === "equity" && chart) chart.resize();
}
function initFolds() {
  const f = folds();
  document.querySelectorAll("[data-fold]").forEach(el => {
    const h = el.querySelector(":scope > h2:first-child");
    if (!h) return;
    h.insertAdjacentHTML("afterbegin", '<span class="fold-btn">▾</span>');
    h.title = "Click to minimise or show this box";
    h.addEventListener("click", ev => {
      if (ev.target.closest("a, button, input, select, label")) return;
      setFold(el, !el.classList.contains("folded"));
    });
    setFold(el, !!f[el.dataset.fold], false);
  });
}
initFolds();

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
  } else if (t.dataset.strat) {
    const r = await post("/trading/strategy-enabled", { sid: t.dataset.strat, key: t.dataset.key || "enabled", on: t.dataset.on });
    if (!r.ok) { alert("Not changed: " + r.error); return; }
  } else if (t.id === "resume-btn") {
    await post("/trading/resume");
  } else if (t.id === "fold-all" || t.id === "unfold-all") {
    document.querySelectorAll("[data-fold]").forEach(el => setFold(el, t.id === "fold-all"));
    return;
  } else if (t.id === "scan-btn") {
    await post("/trading/scan");
    setTimeout(refresh, 4000);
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
  } else if (t.id === "game-close") {
    hideGame(); return;
  } else if (t.id === "close-all-btn") {
    const n = last.portfolio.positions.length, mode = last.settings.mode.toUpperCase();
    if (!confirm(`${mode}: close ALL ${n} open positions now?\n\nAuto-trading will be turned off. Each position is exited at the market` +
                 (last.settings.mode === "paper" ? " (the best bid/ask)." : ", sweeping the book; anything that can't fill is left open and reported."))) return;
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
refresh().then(() => {
  const m = location.hash.match(/^#game=(.+)$/);
  if (m) showGame(decodeURIComponent(m[1]));
});
setInterval(() => { if (!document.hidden) refresh(); }, 3000);   // positions are priced from the real-time Kalshi feed

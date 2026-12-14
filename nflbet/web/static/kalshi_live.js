// Real-time Kalshi prices on every page: polls /api/kalshi/live (the server holds a websocket to Kalshi) every 2 s
// while the tab is visible. Fills [data-kalshi-home|away|vol=<game id>], [data-kalshi-table=<game id>] and
// [data-kalshi-age]; a value that moved flashes green (up) or red (down).
(function () {
  const e = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const pct = (v, d = 0) => v == null ? "–" : (v * 100).toFixed(d) + "%";
  const c = v => v == null ? "–" : Math.round(v * 100) + "¢";
  const table = document.querySelector("[data-kalshi-table]");
  const game = table ? table.dataset.kalshiTable : null;
  let timer = null;
  function set(el, text, moved) {
    if (el.textContent === text) return;
    el.textContent = text;
    if (moved) { el.classList.remove("kl-up", "kl-down"); void el.offsetWidth; el.classList.add(moved > 0 ? "kl-up" : "kl-down"); }
  }
  function each(attr, fn) { document.querySelectorAll(`[${attr}]`).forEach(el => fn(el, el.getAttribute(attr))); }
  function render(d) {
    const live = d.age != null && d.age < 15;
    document.querySelectorAll(".kl-dot").forEach(x => x.classList.toggle("on", live));
    const src = d.source === "websocket" ? "live" : d.source === "polling" ? "polling" : "";
    each("data-kalshi-age", el => {
      el.textContent = d.age == null ? "connecting…" : `${src}${d.env === "demo" ? " (demo)" : ""} · ${d.age < 2 ? "now" : Math.round(d.age) + "s ago"}`;
      el.title = d.error || "";
    });
    const g = d.games || {};
    each("data-kalshi-home", (el, id) => { if (g[id]) set(el, pct(g[id].home_prob, el.tagName === "B" ? 1 : 0), g[id].moved); });
    each("data-kalshi-away", (el, id) => { if (g[id]) set(el, pct(g[id].away_prob, 1), -g[id].moved); });
    each("data-kalshi-vol", (el, id) => { if (g[id]) set(el, Math.round(g[id].volume).toLocaleString(), 0); });
    if (table && d.quotes) {
      const kind = { game: "Winner", spread: "Spread", total: "Total" };
      const name = q => q.kind === "game" ? `${q.team} wins` : q.kind === "spread" ? `${q.team} wins by ${q.strike}+` : `Over ${q.strike}`;
      const rows = d.quotes.map(q => `<tr><td>${kind[q.kind]}</td><td>${e(name(q))}<br><span class="muted">${e(q.ticker)}</span></td>
        <td class="num ${q.moved > 0 ? "kl-up" : q.moved < 0 ? "kl-down" : ""}">${c(q.yes_bid)}</td><td class="num">${c(q.yes_ask)}</td>
        <td class="num">${c(q.last)}</td><td class="num">${q.mid != null ? (q.mid * 100).toFixed(1) + "%" : "–"}</td>
        <td class="num">${Math.round(q.volume || 0).toLocaleString()}</td></tr>`).join("");
      table.innerHTML = `<tr><th>Market</th><th>Contract</th><th class="num">YES bid</th><th class="num">YES ask</th><th class="num">Last</th><th class="num">Implied</th><th class="num">Volume</th></tr>` +
        (rows || `<tr><td colspan="7" class="muted">No open Kalshi contracts on this game.</td></tr>`);
    }
  }
  async function load() {
    clearTimeout(timer);
    try {
      const r = await fetch("/api/kalshi/live" + (game ? "?game=" + encodeURIComponent(game) : ""));
      if (r.ok) render(await r.json());
    } catch (err) { /* keep the last prices shown */ }
    timer = setTimeout(load, document.hidden ? 60000 : 2000);
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
  load();
})();

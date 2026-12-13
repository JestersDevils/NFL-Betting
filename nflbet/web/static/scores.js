// Live score strip under the menu on every page: polls /api/scores (every 30 s while games are live, else 5 min).
(function () {
  const bar = document.getElementById("scorebar");
  if (!bar) return;
  const e = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const kick = iso => new Date(iso).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" });
  let timer = null;
  function total(g) {
    if (g.points == null) return g.line != null ? `O/U ${g.line}` : "";
    if (g.line == null) return `${g.points} pts`;
    const d = g.points - g.line;
    const v = g.state === "post" ? (d > 0 ? "over" : d < 0 ? "under" : "push")
                                 : (d > 0 ? "over" : `${Math.abs(d).toFixed(1).replace(/\.0$/, "")} to go`);
    return `${g.points} pts · O/U ${g.line} · ${v}`;
  }
  function card(g) {
    const pre = g.state === "pre", hs = g.home_score, as = g.away_score;
    const aw = !pre && hs != null && as != null && as < hs ? "lose" : "", hw = !pre && hs != null && as != null && hs < as ? "lose" : "";
    const st = pre ? kick(g.kickoff) : (g.detail || (g.state === "post" ? "Final" : "Live"));
    return `<a class="sb-game ${g.state === "in" ? "live" : ""}" href="/game/${encodeURIComponent(g.id)}" title="${e(g.away)} @ ${e(g.home)}: ${e(total(g))}">
      <span class="tm ${aw}">${e(g.away)}</span><span class="sc ${aw}">${pre ? "" : e(as)}</span>
      <span class="tm ${hw}">${e(g.home)}</span><span class="sc ${hw}">${pre ? "" : e(hs)}</span>
      <span class="st">${e(st)}</span><span class="tot">${e(total(g))}</span></a>`;
  }
  async function load() {
    clearTimeout(timer);
    let live = 0;
    try {
      const r = await fetch("/api/scores");
      const d = await r.json();
      live = d.live;
      if (d.games.length) {
        bar.hidden = false;
        const done = d.games.filter(g => g.state === "post").length;
        document.getElementById("sb-sum").innerHTML = (d.week && d.week.week ? `Week ${e(d.week.week)}<br>` : "") +
          `${live ? `<b style="color:var(--good)">${live} live</b> · ` : ""}${done}/${d.games.length} final<br>${d.points} pts scored`;
        const order = { in: 0, pre: 1, post: 2 };   // live first, then upcoming, then final
        const games = d.games.slice().sort((a, b) => (order[a.state] ?? 1) - (order[b.state] ?? 1));
        document.getElementById("sb-games").innerHTML = games.map(card).join("");
      }
    } catch (err) { /* keep the last scores shown */ }
    timer = setTimeout(load, document.hidden ? 300000 : live ? 30000 : 300000);
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
  load();
})();

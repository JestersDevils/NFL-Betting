"""Posts from NFL insiders and news accounts on Bluesky, X (Twitter) and Threads.

Bluesky: the public AppView API, no key needed (app.bsky.feed.getAuthorFeed).
X: the official API v2, only when an X API bearer token is saved in Settings (X has no free read access;
   reads are billed by X per post).
Threads: Meta's Threads API profile discovery (GET /profile_posts?username=), only when a Threads access token is
   saved in Settings. The token's app needs the threads_basic and threads_profile_discovery permissions, and Meta
   must grant advanced access before other people's public profiles can be read (standard access only reaches
   Meta's own accounts). Only public profiles with 100+ followers; 1,000 requests a day, so each account is read
   at most every THREADS_MIN_INTERVAL minutes.

Each new post is tagged with the teams it mentions (team names, nicknames, hashtags, and player names from
the current rosters and injury reports) and flagged when it reads like injury / availability news. A flagged
post about a team playing in the next few days is recorded as a news event, which the maker strategy already
treats as a reason to stop quoting that game for a while (stale quotes are what informed traders pick off).

Posts also change the model. A sentence that names a player and says he is ruled out / doubtful / questionable,
or that he will play, becomes a status report (social_status). merge_injuries() lays the latest report per
player over the ESPN injury list, so "expected to play" removes a questionable player's discount and "ruled
out" applies the full one hours before the official inactives. The trading engine rebuilds every game's
inputs each minute, so its edges move at once, and pull_social re-runs the site's predictions.
"""
import logging
import re
from datetime import datetime, timedelta, timezone

from .. import db
from ..config import Config
from ..http import get_json
from ..teams import TEAMS, text_patterns

log = logging.getLogger("nflbet")

BSKY = "https://public.api.bsky.app/xrpc/"
XAPI = "https://api.x.com/2/"
THREADS = "https://graph.threads.net/v1.0/"
THREADS_MIN_INTERVAL = 15   # minutes between Threads pulls (Meta allows 1,000 requests a day per user)
META_KEY = "social_accounts"
X_MIN_INTERVAL = 15     # minutes between X pulls (X bills every post read)

# name, X handle, Bluesky handle, Threads handle. Bluesky handles were checked on 2026-12-13: Rapoport and
# 32BeatWriters post there; Schefter, PFF, MySportsUpdate and NFLBet have accounts but have not posted in a long
# time (X only). Threads handles are the Instagram usernames, assumed to match the X handles (not checked: the
# API needs a token); a handle Threads doesn't know is reported on the Settings page and can be edited there.
DEFAULT_ACCOUNTS = [
    {"name": "Ian Rapoport", "x": "RapSheet", "bluesky": "rapsheet.bsky.social", "threads": "rapsheet"},
    {"name": "Adam Schefter", "x": "AdamSchefter", "bluesky": "adamschefter.bsky.social", "threads": "adamschefter"},
    {"name": "32BeatWriters", "x": "32BeatWriters", "bluesky": "32beatwriters.com", "threads": "32beatwriters"},
    {"name": "PFF", "x": "PFF", "bluesky": "profootballfocus.bsky.social", "threads": "pff"},
    {"name": "MySportsUpdate", "x": "MySportsUpdate", "bluesky": "mysportsupdate.bsky.social", "threads": "mysportsupdate"},
    {"name": "ProFootballChase", "x": "ProFootballChase", "bluesky": "", "threads": "profootballchase"},
    {"name": "NFLBet", "x": "NFLBet", "bluesky": "nflbet.bsky.social", "threads": "nflbet"},
    {"name": "NFL News Reposter (bot)", "x": "", "bluesky": "nflnewsreposterbot.bsky.social", "threads": ""},
]

# availability / status language (what moves a line); "questionable" etc. on their own count
NEWS_RE = re.compile(
    r"\b(ruled out|will not play|won'?t play|not expected to play|expected to (?:miss|play|start|return)|"
    r"out (?:for|vs\.?|against|this|sunday|monday|thursday|saturday)|inactive|doubtful|questionable|"
    r"game[- ]time decision|injur\w*|carted|torn|tore|fracture\w*|concussion|ankle|knee|hamstring|"
    r"(?:placed|place|placing) on (?:ir|injured reserve)|injured reserve|\bir\b|activated|designated to return|"
    r"suspend\w*|benched|will start|to start|starting (?:qb|quarterback)|limited practice|did not practice|dnp|"
    r"full practice|return(?:s|ing)? to practice|released|waived|trade[ds]?|signing|signed)\b", re.I)
NAME_RE = re.compile(r"\b([A-Z][a-zA-Z.'\-]+(?:[ \u00a0]+[A-Z][a-zA-Z.'\-]+){1,5})\b")   # runs like "Lions RB Jahmyr Gibbs"


# ---------------------------------------------------------------- accounts
def accounts():
    got = db.get_meta(META_KEY)
    out = got if isinstance(got, list) and got else [dict(a) for a in DEFAULT_ACCOUNTS]
    for a in out:       # lists saved before Threads: follow the same person there under the X handle
        if "threads" not in a:
            a["threads"] = (a.get("x") or "").lower()
    return out


def save_accounts(text):
    """One account per line: name | X handle | Bluesky handle | Threads handle (any handle may be blank;
    a line with three fields keeps the X handle for Threads)."""
    out = []
    for line in (text or "").splitlines():
        parts = [p.strip().lstrip("@") for p in line.split("|")]
        if not any(parts):
            continue
        has_threads = len(parts) >= 4
        parts += [""] * (4 - len(parts))
        name, x, bs, th = parts[:4]
        if not has_threads:
            th = x.lower()
        if not (x or bs or th):
            continue
        out.append({"name": name or x or bs or th, "x": x, "bluesky": bs, "threads": th})
    db.set_meta(META_KEY, out)
    return out


def accounts_text():
    return "\n".join(f"{a['name']} | {a.get('x') or ''} | {a.get('bluesky') or ''} | {a.get('threads') or ''}"
                     for a in accounts())


# ---------------------------------------------------------------- fetch
def fetch_bluesky(handle, limit=30):
    d, _ = get_json(BSKY + "app.bsky.feed.getAuthorFeed",
                    {"actor": handle, "limit": limit, "filter": "posts_no_replies"}, timeout=20)
    out = []
    for item in d.get("feed", []):
        p = item.get("post") or {}
        rec = p.get("record") or {}
        text = rec.get("text") or ""
        uri = p.get("uri") or ""
        if not text or not uri:
            continue
        author = (p.get("author") or {}).get("handle") or handle
        repost = (item.get("reason") or {}).get("$type", "").endswith("reasonRepost")
        out.append({"id": "bsky:" + uri, "platform": "bluesky", "handle": handle, "author": author,
                    "ts": rec.get("createdAt") or p.get("indexedAt"), "text": text, "repost": int(repost),
                    "url": f"https://bsky.app/profile/{author}/post/{uri.rsplit('/', 1)[-1]}"})
    return out


def x_enabled():
    return bool(Config.X_BEARER_TOKEN or (Config.X_API_KEY and Config.X_API_SECRET))


def x_token(force=False):
    """The saved bearer token, else an app-only token from the API key and secret (OAuth 2 client credentials)."""
    if Config.X_BEARER_TOKEN and not force:
        return Config.X_BEARER_TOKEN
    if not (Config.X_API_KEY and Config.X_API_SECRET):
        return Config.X_BEARER_TOKEN
    import requests
    r = requests.post("https://api.x.com/oauth2/token", auth=(Config.X_API_KEY, Config.X_API_SECRET),
                      data={"grant_type": "client_credentials"}, timeout=20)
    r.raise_for_status()
    tok = r.json()["access_token"]
    Config.set_env("X_BEARER_TOKEN", tok)
    return tok


def _x_get(path, params):
    try:
        d, _ = get_json(XAPI + path, params, headers={"Authorization": f"Bearer {x_token()}"}, timeout=20)
    except Exception as e:  # noqa: BLE001  a revoked token is re-issued once from the key and secret
        if "401" not in str(e) or not Config.X_API_KEY:
            raise
        d, _ = get_json(XAPI + path, params, headers={"Authorization": f"Bearer {x_token(force=True)}"}, timeout=20)
    return d


def fetch_x(handle):
    ids = db.get_meta("x_user_ids") or {}
    uid = ids.get(handle.lower())
    if not uid:
        uid = (_x_get(f"users/by/username/{handle}", {}).get("data") or {}).get("id")
        if not uid:
            return []
        ids[handle.lower()] = uid
        db.set_meta("x_user_ids", ids)
    since = (db.get_meta("x_since_ids") or {}).get(uid)
    params = {"max_results": 10, "exclude": "replies", "tweet.fields": "created_at"}
    if since:
        params["since_id"] = since
    d = _x_get(f"users/{uid}/tweets", params)
    out = []
    for t in d.get("data") or []:
        out.append({"id": "x:" + t["id"], "platform": "x", "handle": handle, "author": handle,
                    "ts": t.get("created_at"), "text": t.get("text") or "", "repost": int(t.get("text", "").startswith("RT @")),
                    "url": f"https://x.com/{handle}/status/{t['id']}"})
    newest = (d.get("meta") or {}).get("newest_id")
    if newest:
        s = db.get_meta("x_since_ids") or {}
        s[uid] = newest
        db.set_meta("x_since_ids", s)
    return out


def threads_enabled():
    return bool(Config.THREADS_ACCESS_TOKEN)


def fetch_threads(handle, limit=10):
    """A public Threads profile's newest posts (Threads API profile discovery)."""
    since = (db.get_meta("threads_since") or {}).get(handle.lower())
    params = {"username": handle, "limit": limit, "access_token": Config.THREADS_ACCESS_TOKEN,
              "fields": "id,text,timestamp,permalink,username,media_type,is_quote_post,reposted_post"}
    if since:
        params["since"] = since
    d = _threads_get("profile_posts", params)
    out, newest = [], since
    for t in d.get("data") or []:
        text = t.get("text") or ""
        if not text or not t.get("id"):
            continue
        ts = t.get("timestamp")
        out.append({"id": "threads:" + t["id"], "platform": "threads", "handle": handle,
                    "author": t.get("username") or handle, "ts": _iso(ts), "text": text,
                    "repost": int(bool(t.get("reposted_post")) or t.get("media_type") == "REPOST_FACADE"),
                    "url": t.get("permalink") or f"https://www.threads.com/@{handle}"})
        try:
            stamp = int(datetime.fromisoformat(_iso(ts).replace("Z", "+00:00")).timestamp())
            newest = max(newest or 0, stamp + 1)
        except (TypeError, ValueError):
            pass
    if newest and newest != since:
        s = db.get_meta("threads_since") or {}
        s[handle.lower()] = newest
        db.set_meta("threads_since", s)
    return out


class ThreadsError(Exception):
    def __init__(self, status, code, message):
        super().__init__(f"HTTP {status}, Threads error {code}: {message}")
        self.status, self.code = status, code


def _threads_get(path, params):
    """GET from the Threads API. Errors carry Meta's error code and message only: never the URL, which holds
    the access token."""
    from ..http import SESSION
    r = SESSION.get(THREADS + path, params=params, timeout=20)
    if r.status_code != 200:
        try:
            err = r.json().get("error") or {}
        except ValueError:
            err = {}
        raise ThreadsError(r.status_code, err.get("code"), (err.get("message") or r.reason or "")[:200])
    return r.json()


def _iso(ts):
    """Threads timestamps look like 2026-12-15T18:04:05+0000; make them ISO 8601 with a colon."""
    if ts and re.search(r"[+-]\d{4}$", ts):
        ts = ts[:-2] + ":" + ts[-2:]
    return ts


# ---------------------------------------------------------------- tagging
def _player_index():
    """lower-case full name -> team, from the latest nflverse rosters and the ESPN injury reports."""
    idx = {}
    season = db.query_one("SELECT MAX(season) AS s FROM nflv_rosters")
    if season and season["s"]:
        for r in db.query("SELECT name, team FROM nflv_rosters WHERE season=?", (season["s"],)):
            if r["name"]:
                idx[r["name"].lower()] = r["team"]
    for r in db.query("SELECT player, team FROM injuries"):
        if r["player"]:
            idx[r["player"].lower()] = r["team"]
    return idx


def tag(text, pats, players):
    """-> (sorted team abbreviations mentioned, players mentioned [(name, team)], is_news)."""
    teams = {abbr for abbr, rx in pats.items() if rx.search(text)}
    found = []
    for m in NAME_RE.finditer(text):
        words = m.group(1).split()
        for n in (3, 2):                     # "Tommy DeVito", "Amon-Ra St. Brown"
            for i in range(len(words) - n + 1):
                name = " ".join(words[i:i + n]).lower()
                if name in players:
                    found.append((" ".join(words[i:i + n]), players[name]))
                    teams.add(players[name])
    return sorted(t for t in teams if t in TEAMS), found, bool(NEWS_RE.search(text))


# availability verdicts, strongest first; "listed as questionable ... expected to play" reads as active
STATUS_RES = [
    ("questionable", re.compile(   # hedged: "a chance he's held out", "could miss"
        r"chance (?:he'?s|he is|he'?ll be|that he)? ?(?:held out|out|miss|sit)|(?:could|may|might) "
        r"(?:miss|sit|be (?:held )?out|not play)|in danger of missing|status .{0,40}(?:in question|uncertain|"
        r"in doubt|up in the air)|putting his status", re.I)),
    ("out", re.compile(
        r"ruled out|will not (?:play|suit up|dress)|won'?t (?:play|suit up)|not (?:expected|going|likely) to play|"
        r"will (?:miss|sit)|expected to miss|\bis out\b|\bout (?:for|vs\.?|against|this|today|tonight|sunday|"
        r"monday|thursday|saturday|indefinitely|several|multiple)|\binactive\b|placed on (?:ir|injured reserve)|"
        r"\bto (?:ir|injured reserve)\b|season[- ]ending|suspend\w*|done for the (?:season|year)|"
        r"torn (?:acl|achilles)", re.I)),
    ("doubtful", re.compile(r"unlikely to (?:play|go|suit up)|\bdoubtful\b|not expected to suit", re.I)),
    ("active", re.compile(
        r"(?<!not )(?<!un)(?:expected|likely|set|slated|on track|planning|plans) to (?:play|go|start|suit up|be active|"
        r"return)|expect(?:s|ed)? (?:him|he) to (?:play|go|start|suit up)|will (?:play|start|return|suit up)|\bis active\b|\bactive (?:today|tonight)|good to go|"
        r"cleared (?:to play|concussion|the concussion|from)|off the injury report|\bactivated\b|full go|"
        r"no injury designation", re.I)),
    ("questionable", re.compile(r"game[- ]time decision|\bquestionable\b|status .{0,40}(?:in question|uncertain|"
                                r"in doubt|up in the air)|putting his status", re.I)),
]
SENT_SPLIT = re.compile(r"\n+|(?<=[.!?])(?<!\bSt\.)(?<!\bJr\.)(?<!\bSr\.)(?<!\bvs\.)\s+(?=[A-Z\"'])")


def statuses_in(text, players):
    """-> [(name, team, status)]: each sentence's verdict goes to the player it is about (the last one named
    before the verdict, else the first one after it)."""
    out = {}
    for sent in SENT_SPLIT.split(text or ""):
        hit = next(((st, m) for st, rx in STATUS_RES for m in [rx.search(sent)] if m), None)
        if not hit:
            continue
        st, m = hit
        named = []
        for nm in NAME_RE.finditer(sent):
            words = nm.group(1).split()
            for n in (3, 2):
                for i in range(len(words) - n + 1):
                    name = " ".join(words[i:i + n])
                    if name.lower() in players:
                        named.append((nm.start(), name, players[name.lower()]))
        if not named:
            continue
        before = [x for x in named if x[0] < m.start()]
        _, name, team = (before[-1] if before else named[0])
        out.setdefault(name, (name, team, st))     # first verdict per player in a post wins
    return list(out.values())


def _positions():
    pos = {}
    season = db.query_one("SELECT MAX(season) AS s FROM nflv_rosters")
    if season and season["s"]:
        for r in db.query("SELECT name, position FROM nflv_rosters WHERE season=?", (season["s"],)):
            if r["name"]:
                pos[r["name"].lower()] = r["position"]
    for r in db.query("SELECT player, position FROM injuries"):
        if r["player"] and r["position"]:
            pos[r["player"].lower()] = r["position"]
    return pos


def _dt(v):
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def merge_injuries(game_id, official, kickoff=None):
    """The ESPN injury rows for a game with the latest insider report per player laid over them.
    active -> the player is dropped; out / doubtful / questionable -> that status (added if ESPN lacks him)."""
    since = (datetime.now(timezone.utc) - timedelta(days=6)).isoformat()
    rows = db.query("SELECT * FROM social_status WHERE game_id=? AND ts>=? ORDER BY ts", (game_id, since))
    if kickoff:
        ko = _dt(kickoff)
        rows = [r for r in rows if ko is None or (_dt(r["ts"]) or ko) <= ko]
    if not rows:
        return official
    latest = {}
    for r in rows:
        latest[(r["team"], r["player"].lower())] = r
    out, seen = [], set()
    for inj in official:
        key = (inj["team"], (inj.get("player") or "").lower())
        r = latest.get(key)
        if r:
            seen.add(key)
            if r["status"] == "active":
                continue
            inj = {**inj, "status": r["status"], "via": r["account"]}
        out.append(inj)
    for key, r in latest.items():
        if key not in seen and r["status"] != "active":
            out.append({"game_id": game_id, "team": r["team"], "player": r["player"], "position": r["position"],
                        "status": r["status"], "detail": "insider report", "via": r["account"]})
    return out


def insider_changes(game_id, official, kickoff=None):
    """Human-readable list of where insiders differ from the ESPN report, for the game page."""
    merged = {(i["team"], (i.get("player") or "").lower()): i for i in merge_injuries(game_id, official, kickoff)}
    base = {(i["team"], (i.get("player") or "").lower()): i for i in official}
    notes = []
    for k, i in base.items():
        if k not in merged:
            notes.append(f"{i['player']} ({i['team']}): {i['status']} on ESPN, expected to play per insiders")
        elif merged[k].get("via") and merged[k]["status"] != i["status"]:
            notes.append(f"{i['player']} ({i['team']}): {i['status']} on ESPN, {merged[k]['status']} per {merged[k]['via']}")
    for k, i in merged.items():
        if k not in base:
            notes.append(f"{i['player']} ({i['team']}): {i['status']} per {i['via']} (not on ESPN report)")
    return notes


def _games_by_team(days=8):
    now = datetime.now(timezone.utc)
    out = {}
    for g in db.query("SELECT id, home, away, kickoff FROM games WHERE status='pre' AND kickoff>=? AND kickoff<=? "
                      "ORDER BY kickoff", ((now - timedelta(hours=4)).isoformat(), (now + timedelta(days=days)).isoformat())):
        for t in (g["home"], g["away"]):
            out.setdefault(t, g)
    return out


# ---------------------------------------------------------------- pull
def pull():
    """Fetch every account, store new posts, tag them, and record fresh availability news per game."""
    accts = accounts()
    have = {r["id"] for r in db.query("SELECT id FROM social_posts WHERE fetched_at>=?",
                                      ((datetime.now(timezone.utc) - timedelta(days=14)).isoformat(),))}
    pats, players, games = text_patterns(), _player_index(), _games_by_team()
    positions = _positions()
    now = db.utcnow()
    fresh = datetime.now(timezone.utc) - timedelta(hours=3)
    new = errs = 0
    changed = set()
    x_err = th_err = ""
    n_bs = n_x = n_th = 0
    th_missing = []
    last_th = db.get_meta("last_threads_pull")
    th_due = threads_enabled() and (not last_th or datetime.now(timezone.utc) - datetime.fromisoformat(last_th)
                                                   >= timedelta(minutes=THREADS_MIN_INTERVAL))
    last_x = db.get_meta("last_x_pull")
    x_due = x_enabled() and (not last_x or datetime.now(timezone.utc) - datetime.fromisoformat(last_x)
                                             >= timedelta(minutes=X_MIN_INTERVAL))
    for a in accts:
        posts = []
        if a.get("bluesky"):
            n_bs += 1
            try:
                posts += fetch_bluesky(a["bluesky"])
            except Exception as e:  # noqa: BLE001  one account never stops the rest
                errs += 1
                log.info("bluesky %s: %s", a["bluesky"], e)
        if a.get("x") and x_due and not x_err:
            n_x += 1
            try:
                posts += fetch_x(a["x"])
            except Exception as e:  # noqa: BLE001
                log.info("x %s: %s", a["x"], e)
                if "402" in str(e):          # account-wide: no point asking for the other handles
                    x_err = "X refused: no API credits left (add credits at console.x.com)"
                elif "401" in str(e) or "403" in str(e):
                    x_err = f"X refused the credentials ({e})"
                else:
                    errs += 1
        if a.get("threads") and th_due and not th_err:
            n_th += 1
            try:
                posts += fetch_threads(a["threads"])
            except ThreadsError as e:
                log.info("threads %s: %s", a["threads"], e)
                if e.code == 190 or e.status == 401:
                    th_err = "Threads refused the access token (expired or invalid; long-lived tokens last 60 days)"
                elif e.code in (10, 200) or (e.code or 0) in range(200, 300) or e.status == 403:
                    th_err = ("Threads refused: the app needs threads_profile_discovery with advanced access "
                              "(standard access only reads Meta's own accounts)")
                elif e.code in (4, 17, 32, 613):
                    th_err = "Threads rate limit reached (1,000 requests a day); trying again later"
                elif e.status in (400, 404):
                    th_missing.append(a["threads"])     # unknown, private or under 100 followers
                else:
                    errs += 1
            except Exception as e:  # noqa: BLE001
                log.info("threads %s: %s", a["threads"], type(e).__name__)
                errs += 1
        for p in posts:
            if p["id"] in have:
                continue
            have.add(p["id"])
            teams, players_found, is_news = tag(p["text"], pats, players)
            game_ids = sorted({games[t]["id"] for t in teams if t in games})
            sts = [(n, t, st) for n, t, st in statuses_in(p["text"], players) if t in games]
            with db.connect() as c:
                c.execute("""INSERT OR IGNORE INTO social_posts(id, platform, account, handle, author, ts, text, url,
                             repost, teams, players, game_ids, is_news, fetched_at, statuses)
                             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (p["id"], p["platform"], a["name"], p["handle"], p["author"], p["ts"], p["text"], p["url"],
                           p["repost"], ",".join(teams), "; ".join(f"{n} ({t})" for n, t in players_found),
                           ",".join(game_ids), int(is_news), now,
                           "; ".join(f"{n}: {'expected to play' if st == 'active' else st}" for n, t, st in sts)))
                for n, t, st in sts:
                    gid = games[t]["id"]
                    c.execute("INSERT OR REPLACE INTO social_status(post_id, game_id, team, player, position, status, "
                              "ts, account) VALUES(?,?,?,?,?,?,?,?)",
                              (p["id"], gid, t, n, positions.get(n.lower()), st,
                               (p["ts"] or now).replace("Z", "+00:00"), a["name"]))
                    changed.add(gid)
                try:
                    ts = datetime.fromisoformat((p["ts"] or "").replace("Z", "+00:00"))
                except ValueError:
                    ts = None
                if is_news and game_ids and ts and ts >= fresh:
                    for gid in game_ids:
                        c.execute("INSERT INTO news_events(game_id, ts, kind, note) VALUES(?,?,?,?)",
                                  (gid, now, "social", f"{a['name']}: {p['text'][:300]}"))
            new += 1
    db.set_meta("last_social_pull", now)
    if x_due:
        db.set_meta("last_x_pull", now)
    if th_due:
        db.set_meta("last_threads_pull", now)
        db.set_meta("threads_error", th_err or (f"Threads profiles not found or not public (100+ followers): "
                                                f"{', '.join(th_missing)}" if th_missing else ""))
    where = f"{n_bs} Bluesky" + (f", {n_x} X" if n_x else ", X not due" if x_enabled() else ", X off (no API token)") \
        + (f", {n_th} Threads" if n_th else ", Threads not due" if threads_enabled() else ", Threads off (no token)")
    global LAST_CHANGED
    LAST_CHANGED = changed
    db.set_meta("x_error", x_err if x_due else db.get_meta("x_error"))
    return ((x_err + ". ") if x_err else "") + ((th_err + ". ") if th_err else "") + (f"{new} new posts from {where} accounts" + (f"; {len(changed)} games with player status reports" if changed else "")
            + (f"; {errs} fetch errors" if errs else ""))


LAST_CHANGED = set()   # games whose insider statuses changed in the last pull (pull_social re-predicts them)


def recent(hours=48, game_id=None, team=None, news_only=False, limit=200):
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M")
    q, args = "SELECT * FROM social_posts WHERE ts>=?", [since]
    if game_id:
        q += " AND (',' || game_ids || ',') LIKE ?"
        args.append(f"%,{game_id},%")
    if team:
        q += " AND (',' || teams || ',') LIKE ?"
        args.append(f"%,{team},%")
    if news_only:
        q += " AND is_news=1"
    return db.query(q + " ORDER BY ts DESC LIMIT ?", (*args, limit))

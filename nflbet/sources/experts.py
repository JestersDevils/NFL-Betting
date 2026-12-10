"""Expert picks.

1. CBS Sports expert-picks tables (structured: one column per expert, SU and ATS).
2. Generic "picks / predictions" article crawler for the index pages in expert_sources.json
   (CBS, NBC Sports, FOX Sports, ESPN, Yahoo, USA Today, SI, ...). It follows links whose URL
   looks like a weekly picks article, then extracts lines such as "Pick: Chiefs -3",
   "Prediction: Bills 27, Dolphins 20", "The pick: Under". Best-effort: site layouts change,
   and anything it can't parse is simply skipped. Manual picks can be added in the UI.
"""
import json
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..config import Config
from ..http import get_text
from ..teams import team_abbr, text_patterns

CBS_URLS = {
    "su": "https://www.cbssports.com/nfl/picks/experts/straight-up/",
    "ats": "https://www.cbssports.com/nfl/picks/experts/against-the-spread/",
}

DEFAULT_SOURCES = {
    "article_index_pages": {
        "CBS Sports": ["https://www.cbssports.com/nfl/", "https://www.cbssports.com/nfl/picks/"],
        "NBC Sports": ["https://www.nbcsports.com/nfl", "https://www.nbcsports.com/betting/nfl"],
        "FOX Sports": ["https://www.foxsports.com/nfl", "https://www.foxsports.com/stories/nfl"],
        "ESPN": ["https://www.espn.com/nfl/", "https://www.espn.com/espn/betting/"],
        "Yahoo Sports": ["https://sports.yahoo.com/nfl/"],
        "USA Today": ["https://www.usatoday.com/sports/nfl/"],
        "Sports Illustrated": ["https://www.si.com/nfl"],
    },
    "extra_article_urls": [],
    "max_articles_per_source": 6,
}

LINK_RE = re.compile(r"(pick|prediction|best-bet|expert)", re.I)
# singular labels only ("picks:" is usually a headline); the pick must be on the same line as the label
PICK_RE = re.compile(
    r"(?:^|\b)(?:the\s+)?(?:pick|prediction|predicted winner|projected winner|winner|best bet|lean|verdict)\b"
    r"[ \t]*[:\-–—][ \t]*([^\n]{2,90})", re.I)
SCORE_RE = re.compile(r"([A-Za-z0-9 .']+?)\s+(\d{1,2})\s*[,\-–]\s*([A-Za-z0-9 .']+?)\s+(\d{1,2})\b")
LINE_RE = re.compile(r"([+-]\d{1,2}(?:\.5)?)|\b(pk|pick'?em)\b", re.I)


def load_sources():
    p = Config.EXPERT_SOURCES_PATH
    if not p.exists():
        p.write_text(json.dumps(DEFAULT_SOURCES, indent=2))
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return DEFAULT_SOURCES


# ---------------------------------------------------------------- CBS tables
def fetch_cbs(week=None):
    """-> list of {away, home, expert, pick_team, pick_type, line, source, url}."""
    picks = []
    for ptype, base in CBS_URLS.items():
        for url in ([f"{base}{week}/"] if week else []) + [base]:
            try:
                html = get_text(url)
            except Exception:
                continue
            got = parse_cbs(html, ptype, url)
            picks.extend(got)
            if got:
                break
    return picks


def parse_cbs(html, ptype, url):
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if not table:
        return []
    experts = []
    for n in table.select(".AuthorHeadshotAndName-name"):
        experts.append(" ".join(s.get_text(strip=True) for s in n.find_all("span")) or n.get_text(" ", strip=True))
    out = []
    for row in table.select("tr.TableBase-bodyTr"):
        abbrs = [team_abbr(x.get_text(strip=True)) for x in row.select(".GameMatchup-teamAbbr")]
        if len(abbrs) != 2 or not all(abbrs):
            continue
        away, home = abbrs
        for i, cell in enumerate(row.select("td.TableBase-bodyTd--grouped1")):
            p = cell.select_one(".TableExpertPicks-pick")
            if not p:
                continue
            toks = p.get_text(" ", strip=True).split()
            if not toks:
                continue
            team = team_abbr(toks[0])
            if team not in (home, away):
                continue
            line = None
            if ptype == "ats" and len(toks) > 1:
                try:
                    line = float(toks[1].replace("PK", "0"))
                except ValueError:
                    pass
            out.append({"away": away, "home": home, "pick_team": team, "pick_type": ptype, "line": line,
                        "expert": experts[i] if i < len(experts) else f"CBS expert {i + 1}",
                        "source": "CBS Sports", "url": url, "snippet": " ".join(toks)})
    return out


# ---------------------------------------------------------------- articles
def find_article_links(index_url, week):
    try:
        html = get_text(index_url)
    except Exception:
        return []
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = urljoin(index_url, a["href"])
        if not LINK_RE.search(href) or "nfl" not in href.lower():
            continue
        if any(x in href.lower() for x in ("promo", "fantasy", "draft", "prop", "betting-sites", "betting-apps",
                                            "college", "ncaa", "nba", "mlb", "nhl")):
            continue
        if week and not re.search(rf"week[-_]?{week}\b", href, re.I):
            continue
        if href not in links:
            links.append(href)
    return links


def _author(soup):
    """Byline from meta tags, JSON-LD, or rel=author links."""
    for attrs in ({"name": "author"}, {"property": "article:author"}, {"name": "parsely-author"}):
        m = soup.find("meta", attrs=attrs)
        if m and m.get("content") and not m["content"].startswith("http"):
            return m["content"].strip()
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        for d in data if isinstance(data, list) else [data]:
            a = d.get("author") if isinstance(d, dict) else None
            if isinstance(a, list) and a:
                a = a[0]
            if isinstance(a, dict) and a.get("name"):
                return a["name"]
            if isinstance(a, str):
                return a
    a = soup.find("a", rel="author")
    return a.get_text(strip=True) if a else None


def parse_article(html, games):
    """games: list of (home, away). Returns [{home, away, pick_team, pick_type, line, snippet}] and author."""
    soup = BeautifulSoup(html, "html.parser")
    author = _author(soup)
    title = soup.title.get_text(strip=True) if soup.title else ""
    for s in soup(["script", "style", "nav", "footer", "aside"]):
        s.decompose()
    text = "\n".join(t.get_text(" ", strip=True) for t in soup.find_all(["p", "li", "h2", "h3", "h4", "strong"]))
    pats = text_patterns()
    team_game = {}
    for h, a in games:
        team_game[h] = (h, a)
        team_game[a] = (h, a)

    def teams_in(seg):
        found = []
        for abbr, pat in pats.items():
            m = pat.search(seg)
            if m and abbr in team_game:
                found.append((m.start(), abbr))
        return [a for _, a in sorted(found)]

    picks = {}
    for m in PICK_RE.finditer(text):
        seg = m.group(1).split("\n")[0]
        if re.match(r"\s*(over|under)\b", seg, re.I):
            continue
        sc = SCORE_RE.search(seg)
        team = None
        if sc:
            t1, t2 = teams_in(sc.group(1)), teams_in(sc.group(3))
            if t1 and t2:
                team = t1[0] if int(sc.group(2)) > int(sc.group(4)) else t2[0]
        if not team:
            ts = teams_in(seg)
            if not ts:
                continue
            # "Bears over Jaguars" when the Bears play Miami -> not about this week's game
            if len(ts) > 1 and team_game[ts[0]] != team_game[ts[1]]:
                continue
            # "Falcons at Browns (-3.5)" is a game header, not a pick
            if len(ts) > 1 and re.search(r"\b(at|vs\.?|@)\b", seg, re.I):
                continue
            team = ts[0]
        elif team_game.get(teams_in(sc.group(1))[0]) != team_game.get(teams_in(sc.group(3))[0]):
            continue
        game = team_game[team]
        lm = LINE_RE.search(seg)
        line = None
        is_score = sc or re.search(r"\d{1,2}\s*[-–]\s*\d{1,2}", seg)  # "Packers 30-27 over Bills"
        if lm and not is_score:
            line = 0.0 if lm.group(2) else float(lm.group(1))
            if abs(line) > 24:
                line = None
        ptype = "ats" if line is not None else "su"
        picks[(game, ptype)] = {"home": game[0], "away": game[1], "pick_team": team, "pick_type": ptype,
                                "line": line, "snippet": m.group(0)[:160]}
    return list(picks.values()), author or title[:80]


def fetch_articles(week, games):
    cfg = load_sources()
    maxn = int(cfg.get("max_articles_per_source", 6))
    out, visited = [], []
    jobs = [(src, url) for src, urls in cfg.get("article_index_pages", {}).items() for url in urls]
    seen = set()
    per_source = {}
    targets = []
    for src, idx in jobs:
        for link in find_article_links(idx, week):
            if link in seen or per_source.get(src, 0) >= maxn:
                continue
            seen.add(link)
            per_source[src] = per_source.get(src, 0) + 1
            targets.append((src, link))
    for url in cfg.get("extra_article_urls", []):
        targets.append(("Article", url))
    for src, url in targets:
        try:
            html = get_text(url)
        except Exception:
            continue
        picks, author = parse_article(html, games)
        visited.append({"source": src, "url": url, "picks": len(picks)})
        for p in picks:
            p.update({"source": src, "expert": author or src, "url": url})
            out.append(p)
    return out, visited

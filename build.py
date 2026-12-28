#!/usr/bin/env python3
"""
Build the FIFAGami data artifacts.

Pipeline:
  1. Download (and cache) the source data:
       - martj42/international_results        -> men's match results + former_names
       - martj42/womens-international-results  -> women's match results
       - cnc8/fifa-world-ranking               -> confederation + men's FIFA rank snapshot
       - Wikipedia's ranking data pages        -> current FIFA rankings, men's and women's
  2. Build the canonical "current FIFA member" table (name, code, confederation, rank)
     from the latest ranking snapshot, reconciling ranking names to match-data names.
  3. Normalise every match team name (former-name folding + aliases) so it resolves to a
     canonical member; anything left over is tagged defunct/other.
  4. Aggregate, for each unordered pair of members, the total meetings + first/last year,
     separately for the men's and women's archives.
  5. Emit compact JSON into docs/data/ for the static frontend:
       members.json, matrix_men.json, matrix_women.json, defunct.json,
       matches_*.json (per-meeting detail), years_*.json (slim per-pair meeting years),
       upcoming.json - plus docs/feed.json + docs/feed.xml (the FIFAGami fixture feed).
  6. Validate the artifacts before anything is written where anyone will see it.

Run:  python build.py             # build from cached sources (downloads what is missing)
      python build.py --refresh   # force re-download of every source
      python build.py --derive    # regenerate only the derived artifacts (years, feed,
                                  # flags) from docs/data - no network, seconds not minutes
"""
from __future__ import annotations

import csv
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "data" / "raw"
REF = ROOT / "data"
OUT = ROOT / "docs" / "data"

# --- Sources -----------------------------------------------------------------
# Match data + former names: martj42 (updated regularly — re-run with --refresh for newer
# matches). Confederation + membership: cnc8 snapshot (confederation is stable); its men's rank
# is only an offline fallback. The current FIFA rankings come from RANKING_PAGES, below.
SOURCES = {
    "results_men.csv":
        "https://raw.githubusercontent.com/martj42/international_results/master/results.csv",
    "former_names.csv":
        "https://raw.githubusercontent.com/martj42/international_results/master/former_names.csv",
    "results_women.csv":
        "https://raw.githubusercontent.com/martj42/womens-international-results/master/results.csv",
    "fifa_ranking_men.csv":
        "https://raw.githubusercontent.com/cnc8/fifa-world-ranking/master/fifa_ranking-2020-12-10.csv",
}

CONFED_ORDER = ["AFC", "CAF", "CONCACAF", "CONMEBOL", "OFC", "UEFA"]

# Canonical public URL - absolute links in the syndication feeds and share cards.
SITE_URL = "https://dgoodenough.github.io/fifagami/"

# Ranking-snapshot team name  ->  canonical match-data team name.
# (Only the names that don't already match the martj42 spelling verbatim.)
RANKING_ALIASES = {
    "Brunei Darussalam": "Brunei",
    "Cabo Verde": "Cape Verde",
    "China PR": "China",
    "Chinese Taipei": "Taiwan",
    "Congo DR": "DR Congo",
    "Côte d'Ivoire": "Ivory Coast",
    "IR Iran": "Iran",
    "Korea DPR": "North Korea",
    "Korea Republic": "South Korea",
    "Kyrgyz Republic": "Kyrgyzstan",
    "St. Kitts and Nevis": "Saint Kitts and Nevis",
    "St. Lucia": "Saint Lucia",
    "St. Vincent / Grenadines": "Saint Vincent and the Grenadines",
    "Swaziland": "Eswatini",
    "US Virgin Islands": "United States Virgin Islands",
    "USA": "United States",
}

# Duplicate / variant spellings within the match data that should collapse to one team.
MATCH_NAME_FIXUPS = {
    "U.S. Virgin Islands": "United States Virgin Islands",
}

# --- Current FIFA rankings ----------------------------------------------------
# FIFA has no public API, and FotMob, which used to supply these, began answering 401 on
# 2026-12-02. Wikipedia keeps each full table, with its edition date and FIFA codes, as the
# data page its own ranking templates read. Text there is CC BY-SA 4.0; credited in the footer.
RANKING_PAGES = {
    "men": "Module:SportsRankings/data/FIFA World Rankings",
    "women": "Module:SportsRankings/data/FIFA Women's World Rankings",
}
# Anyone can edit a wiki. Vandalism of these pages has been undone within the hour, so take
# the newest revision that stood for a day rather than whatever is there right now.
RANKING_SETTLE_HOURS = 24
RANKING_MIN_TEAMS = {"men": 200, "women": 180}
# Codes the page spells differently from ours.
RANKING_CODES = {"KOS": "KVX", "SGP": "SIN"}

# --- ESPN fixtures (supplementary source for upcoming games) -----------------
# ESPN's public scoreboard API (no key) lists scheduled internationals further out than
# martj42 does — including women's competitions. Senior national-team competitions only.
ESPN_SLUGS_MEN = [
    "fifa.world", "fifa.worldq.uefa", "fifa.worldq.conmebol", "fifa.worldq.concacaf",
    "fifa.worldq.afc", "fifa.worldq.caf", "fifa.worldq.ofc", "fifa.wcq.ply",
    "fifa.friendly",
    "uefa.euro", "uefa.euroq", "uefa.nations",
    "conmebol.america", "concacaf.gold", "concacaf.gold_qual", "concacaf.nations.league",
    "caf.nations", "caf.nations_qual", "afc.asian.cup", "afc.cupq",
]
ESPN_SLUGS_WOMEN = [
    "fifa.wwc", "fifa.wwcq.ply", "fifa.wworldq.uefa", "fifa.friendly.w", "fifa.shebelieves",
    "uefa.weuro", "uefa.w.nations", "concacaf.womens.championship", "concacaf.w.gold",
    "conmebol.america.femenina", "caf.w.nations", "afc.w.asian.cup", "global.w.finalissima",
]
# How far ahead to look, and how to ask for it.
#
# This used to page through ~120-day `dates=YYYYMMDD-YYYYMMDD` windows. ESPN stopped
# accepting date ranges some time around 2026-09-16 — every width now answers 400 Bad
# Request, including a range of a single day — which emptied the fixture feed for a month.
# A bare `dates=YYYY` still answers, and with an explicit limit it returns the whole
# competition-year instead of the first hundred events. So the horizon is counted in
# calendar years now, and a year arrives in one request instead of seven.
ESPN_HORIZON_DAYS = 730
ESPN_PAGE_LIMIT = 1000
# How far back to look for games already played. The archives run behind — the women's by
# months at times — and until a first meeting reaches them, the return leg looks like the
# first meeting. ESPN knows better, so it is asked.
ESPN_LOOKBACK_DAYS = 183

# ESPN displayName -> canonical member name (only the ones that differ).
ESPN_ALIASES = {
    "USA": "United States",
    "Congo DR": "DR Congo",
    "Bosnia-Herzegovina": "Bosnia and Herzegovina",
    "Czechia": "Czech Republic",
    "Türkiye": "Turkey",
    "Turkiye": "Turkey",
    "Ireland": "Republic of Ireland",
    "Cabo Verde": "Cape Verde",
    "Côte d'Ivoire": "Ivory Coast",
    "Chinese Taipei": "Taiwan",
    "Curacao": "Curaçao",
    "Kyrgyz Republic": "Kyrgyzstan",
    "Macao": "Macau",
    "Sao Tome and Principe": "São Tomé and Príncipe",
    "Sao Tome E Principe": "São Tomé and Príncipe",
    "St. Kitts and Nevis": "Saint Kitts and Nevis",
    "St. Lucia": "Saint Lucia",
    "St. Vincent and the Grenadines": "Saint Vincent and the Grenadines",
    "U.S. Virgin Islands": "United States Virgin Islands",
    "South Korea": "South Korea",
    "North Korea": "North Korea",
    "China PR": "China",
    "IR Iran": "Iran",
    "Korea Republic": "South Korea",
    "Korea DPR": "North Korea",
}

# Curated defunct national teams (no single current successor) for the advanced layer,
# with the confederation their grid block should sit in. Names are exactly as spelled in
# the martj42 match data. (USSR is omitted: martj42 folds it into Russia; Netherlands
# Antilles and Dutch East Indies fold into Curaçao / Indonesia via former_names.)
DEFUNCT_CONFED = {
    "Yugoslavia": "UEFA",              # SFR Yugoslavia; FR Yugoslavia + Serbia & Montenegro
                                       # fold into Serbia via former_names, so are not listed here
    "Czechoslovakia": "UEFA",
    "German DR": "UEFA",               # East Germany
    "Saarland": "UEFA",
    "Vietnam Republic": "AFC",         # South Vietnam
    "North Vietnam": "AFC",
    "Yemen DPR": "AFC",                # South Yemen (state)
    "South Yemen": "AFC",
}


# --- Helpers -----------------------------------------------------------------
def log(msg: str) -> None:
    print(msg, flush=True)


def download_sources(force: bool = False) -> None:
    RAW.mkdir(parents=True, exist_ok=True)
    for fname, url in SOURCES.items():
        dest = RAW / fname
        if dest.exists() and not force:
            log(f"  cached  {fname}")
            continue
        log(f"  fetch   {fname}  <-  {url}")
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                dest.write_bytes(r.read())
        except Exception as e:  # noqa: BLE001
            if dest.exists():
                log(f"  WARN: {fname} fetch failed ({e}); using cached copy")
            else:
                raise


def wikipedia_revisions(**query) -> list[dict]:
    """One call to the MediaWiki API, returning a page's revisions."""
    req = urllib.request.Request(
        "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode({
            "action": "query", "format": "json", "formatversion": "2", "maxlag": "5",
            "prop": "revisions", **query}),
        headers={"User-Agent": "football-rankings-refresh/1.0 (daily; python-urllib)"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())["query"]["pages"][0]["revisions"]
        except urllib.error.HTTPError as e:
            # Runners share addresses, so a 429 is often somebody else's doing. Wait as long
            # as we are told to.
            if e.code not in (429, 503) or attempt == 3:
                raise
            wait = e.headers.get("Retry-After") or ""
            time.sleep(min(int(wait) if wait.isdigit() else 10, 60))
    raise AssertionError("unreachable")


def settled_revision(revisions: list[dict], now: datetime) -> dict | None:
    """The newest revision that went RANKING_SETTLE_HOURS without being replaced.

    Not simply the newest one of that age: vandalism undone in minutes is old enough too,
    and would be picked on the one day its few minutes fell across the cutoff."""
    until = now
    for rev in sorted(revisions, key=lambda r: r["timestamp"], reverse=True):
        since = datetime.fromisoformat(rev["timestamp"].replace("Z", "+00:00"))
        if until - since >= timedelta(hours=RANKING_SETTLE_HOURS):
            return rev
        until = since
    return None


def download_rankings(force: bool = False) -> None:
    """Fetch both ranking pages into data/raw. Best effort: load_ranking carries on with the
    last good ranks if this fails, and --check-rankings says so."""
    for gender, title in RANKING_PAGES.items():
        dest = RAW / f"ranking_{gender}.json"
        if dest.exists() and not force:
            log(f"  cached  {dest.name}")
            continue
        log(f"  fetch   {dest.name}  <-  en.wikipedia.org {title}")
        try:
            history = wikipedia_revisions(titles=title, rvprop="ids|timestamp", rvlimit="50")
            rev = settled_revision(history, datetime.now(timezone.utc))
            if rev is None:
                raise ValueError("no revision has stood long enough")
            page = wikipedia_revisions(revids=rev["revid"], rvprop="content", rvslots="main")
            dest.write_text(json.dumps({
                "fetched": date.today().isoformat(), "revision": rev["timestamp"],
                "text": page[0]["slots"]["main"]["content"]}), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log(f"  WARN: {dest.name} fetch failed ({e}); falling back")


def parse_ranking_page(text: str, gender: str) -> tuple[dict[str, int], date]:
    """(FIFA code -> rank, edition date) from a ranking data page. Raises ValueError on a
    table that does not hang together, which is what a half-finished or bad edit looks like."""
    def section(name: str) -> str:
        found = re.search(rf"^data\.{name}\s*=\s*\{{(.*?)^\s*\}}", text, re.S | re.M)
        if not found:
            raise ValueError(f"no data.{name}")
        return found.group(1)

    when = re.search(r"^data\.updated\s*=\s*\{\s*day\s*=\s*(\d+)\s*,\s*month\s*=\s*['\"](\w+)['\"]"
                     r"\s*,\s*year\s*=\s*(\d+)", text, re.M)
    if not when:
        raise ValueError("no edition date")
    edition = datetime.strptime(" ".join(when.groups()), "%d %B %Y").date()
    if edition > date.today():
        raise ValueError(f"edition is dated in the future: {edition}")

    codes = {name: code for code, name in
             re.findall(r'\{\s*"([A-Z]{3})"\s*,\s*"([^"]+)"\s*\}', section("alias"))}
    # { "Spain", rank, movement, points }
    rows = re.findall(r'\{\s*"([^"]+)"\s*,\s*(\d+)\s*,[^,{}]*,\s*([\d.]+)\s*\}',
                      section("rankings"))
    if len(rows) < RANKING_MIN_TEAMS[gender]:
        raise ValueError(f"only {len(rows)} teams")
    unknown = [name for name, _, _ in rows if name not in codes]
    if unknown:
        raise ValueError(f"teams with no FIFA code: {unknown}")

    ranks, points = [int(r) for _, r, _ in rows], [float(p) for _, _, p in rows]
    if points != sorted(points, reverse=True):
        raise ValueError("points are not in order")
    for place, rank in enumerate(ranks, 1):
        # Level teams share a rank, so a rank repeats the one above or equals its place.
        if rank != place and (place == 1 or rank != ranks[place - 2]):
            raise ValueError(f"rank {rank} in place {place}")
    out = {RANKING_CODES.get(codes[name], codes[name]): rank
           for (name, _, _), rank in zip(rows, ranks)}
    if len(out) != len(rows):
        raise ValueError("a team is listed twice")
    return out, edition


def ranking_label(gender: str, edition: date, teams: int) -> str:
    return (f"FIFA {gender}'s ranking, {edition.day} {edition:%b %Y} ({teams} teams)")


def read_csv(path: Path, encoding: str = "utf-8") -> list[dict]:
    with open(path, encoding=encoding, newline="") as f:
        return list(csv.DictReader(f))


def load_flags() -> dict[str, str]:
    """FIFA/IOC three-letter code -> flag emoji, from data/iso2.csv.

    Most flags are the two regional-indicator letters for the country's ISO 3166-1
    alpha-2 code. The three UK home nations with RGI tag sequences carry them verbatim
    in the `emoji` column; Kosovo and Northern Ireland have no emoji flag at all and
    map to "" (the frontend falls back to the three-letter code)."""
    path = REF / "iso2.csv"
    if not path.exists():
        log("  WARN: data/iso2.csv missing - team flags will be omitted")
        return {}
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(line for line in f if not line.startswith("#")))
    flags = {}
    for r in rows:
        code = (r.get("code") or "").strip()
        iso2 = (r.get("iso2") or "").strip()
        emoji = (r.get("emoji") or "").strip()
        if not code:
            continue
        if emoji:
            flags[code] = emoji
        elif len(iso2) == 2 and iso2.isalpha():
            # regional indicator symbols: 'A' (U+0041) -> U+1F1E6
            flags[code] = "".join(chr(0x1F1E6 + ord(ch.upper()) - ord("A")) for ch in iso2)
        else:
            flags[code] = ""
    return flags


def load_team_ids() -> dict[str, int]:
    """FIFA code -> permanent team id, from data/team_ids.csv."""
    with open(REF / "team_ids.csv", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(line for line in f if not line.startswith("#")))
    ids = {r["code"].strip(): int(r["id"]) for r in rows}
    if len(ids) != len(rows) or len(set(ids.values())) != len(rows):
        raise BuildError("data/team_ids.csv repeats a code or an id")
    return ids


def year_of(datestr: str) -> int | None:
    try:
        return int(datestr[:4])
    except (ValueError, TypeError):
        return None


def latest_match_date(results_file: str) -> str:
    """Most recent match date (ISO strings sort lexically)."""
    return max((row["date"] for row in read_csv(RAW / results_file)), default="")


# --- ESPN upcoming fixtures ---------------------------------------------------
def espn_scoreboard_url(slug: str, year: int) -> str:
    """One competition-year of ESPN's scoreboard.

    The two things that matter are both easy to undo by accident: `dates` takes a bare year
    and nothing else (a range of any width answers 400), and without an explicit limit the
    response stops at the first hundred events, which in a busy competition is March."""
    return (f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}"
            f"/scoreboard?dates={year}&limit={ESPN_PAGE_LIMIT}")


def espn_event_state(ev: dict) -> str:
    """"played", "off" or "open". A game that was postponed or cancelled keeps its original
    date, in the past or the future, so the date alone says nothing about whether it is on."""
    status = ev.get("status") or (ev.get("competitions") or [{}])[0].get("status") or {}
    kind = status.get("type") or {}
    called_off = ("POSTPONED", "CANCELED", "CANCELLED", "ABANDONED", "SUSPENDED")
    if any(word in kind.get("name", "") for word in called_off):
        return "off"
    return "played" if kind.get("completed") else "open"


def collect_espn_events(events: list, comp_name: str, today: date, out: dict) -> set:
    """Fold a response into `out`, {(nameA, nameB): (date, comp)}, earliest meeting first.

    That is the earliest scheduled game or the earliest recent one that was played. A played
    one keeps its real date, so a pair the archive has not caught up with stays on record as
    having met that day ("result pending" in the app) and its return leg is never announced
    as a first meeting. Returns the pairs with a game still to come."""
    scheduled = set()
    since = (today - timedelta(days=ESPN_LOOKBACK_DAYS)).isoformat()
    for ev in events:
        dt = ev.get("date", "")[:10]
        if not dt or dt < since:
            continue
        state = espn_event_state(ev)
        if state == "off" or (state == "open" and dt < today.isoformat()):
            continue                             # not happening then, or no result yet
        try:
            teams = ev["competitions"][0]["competitors"]
            names = [t["team"]["displayName"].strip() for t in teams]
        except (KeyError, IndexError, TypeError):
            continue
        if len(names) != 2:
            continue
        na, nb = (ESPN_ALIASES.get(n, n) for n in names)
        key = tuple(sorted((na, nb)))
        if state == "open":
            scheduled.add(key)
        if key not in out or dt < out[key][0]:
            out[key] = (dt, comp_name)
    return scheduled


def fetch_espn_fixtures(gender: str) -> tuple[dict[tuple[str, str], tuple[str, str]], dict]:
    """Scheduled and recently played internationals from ESPN's public scoreboard,
    {(nameA, nameB): (date, comp)}; see collect_espn_events for which date a pair gets.
    Names are ESPN displayNames run through ESPN_ALIASES (not yet validated against members).
    Entirely best-effort: any slug/chunk failure is skipped so the build never breaks on ESPN.

    Also returns a health record. ESPN is the only source that routinely has anything —
    martj42 lists fixtures in advance only around a tournament draw — so when it stops, the
    whole upcoming feature stops with it, which is worth being able to tell apart from a
    genuinely empty calendar. Reachable-but-yielding-nothing (a renamed league slug, say)
    looks identical from the outside unless the requests are counted, so they are."""
    slugs = ESPN_SLUGS_MEN if gender == "men" else ESPN_SLUGS_WOMEN
    # ESPN's edge now 403s browser-like User-Agents (bot detection on fake "Mozilla" strings);
    # a plain curl UA passes. If they ever block this too, every request will 403 and the
    # all-requests-failed guard below will surface it instead of silently emptying the list.
    ua = "curl/8.4.0"
    today = date.today()
    # Every calendar year the lookback and the horizon touch. A year with nothing scheduled in it costs one
    # request and answers 200 with no events, which is cheaper than working out in advance
    # which years a competition runs in — and it keeps the list whole across New Year.
    years = list(range((today - timedelta(days=ESPN_LOOKBACK_DAYS)).year,
                       (today + timedelta(days=ESPN_HORIZON_DAYS)).year + 1))

    out: dict[tuple[str, str], tuple[str, str]] = {}
    scheduled: set[tuple[str, str]] = set()
    fails = 0
    events = 0
    why: dict[str, int] = {}
    for slug in slugs:
        for yr in years:
            url = espn_scoreboard_url(slug, yr)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": ua})
                data = json.loads(urllib.request.urlopen(req, timeout=30).read())
            except urllib.error.HTTPError as e:
                fails += 1
                why[f"HTTP {e.code}"] = why.get(f"HTTP {e.code}", 0) + 1
                continue
            except Exception as e:  # noqa: BLE001
                fails += 1
                why[type(e).__name__] = why.get(type(e).__name__, 0) + 1
                continue
            events += len(data.get("events") or [])
            comp_name = ((data.get("leagues") or [{}])[0].get("name")
                         or slug).strip()
            scheduled |= collect_espn_events(data.get("events") or [], comp_name, today, out)
    total_reqs = len(slugs) * len(years)
    health = {"requests": total_reqs, "failed": fails, "events": events,
              "fixtures": len(scheduled), "why": why}
    log(f"  ESPN {gender}: {len(scheduled)} scheduled fixtures from {events} events "
        f"({len(slugs)} comps x {len(years)} years, {fails} failed requests"
        + (f": {why}" if why else "") + ")")
    if total_reqs and fails == total_reqs:
        log(f"  WARNING: ESPN {gender} — ALL {total_reqs} requests failed ({why}); the feed "
            f"is down or blocking us (upcoming FIFAGami will rely on martj42 alone).")
    elif not scheduled:
        log(f"  WARNING: ESPN {gender} — {total_reqs - fails} requests answered and returned "
            f"{events} events, but no scheduled fixtures came out of them. If the answers "
            f"are empty, the league slugs may have been renamed.")
    return out, health


# --- Step 2: canonical member table ------------------------------------------
def load_ranking(gender: str, names: dict[str, str]) -> tuple[dict[str, int], str | None, str | None]:
    """Return (canonical_name -> rank, source label, day a source last answered).

    Priority: a hand-maintained data/ranking_<gender>.csv override, else the current
    ranking page, else whatever the last build had. The day is None when nobody is being asked,
    which is the case for the override. `names` maps FIFA codes to member names."""
    override = REF / f"ranking_{gender}.csv"
    if override.exists():
        ranks = {r["name"].strip(): int(r["rank"]) for r in read_csv(override)}
        return ranks, f"data/ranking_{gender}.csv ({len(ranks)} teams)", None

    saved = RAW / f"ranking_{gender}.json"
    if saved.exists():
        try:
            doc = json.loads(saved.read_text(encoding="utf-8"))
            by_code, edition = parse_ranking_page(doc["text"], gender)
            strangers = sorted(set(by_code) - set(names))
            if strangers:
                raise ValueError(f"codes that are not FIFA members: {strangers}")
            ranks = {names[code]: rank for code, rank in by_code.items()}
            return ranks, ranking_label(gender, edition, len(ranks)), doc["fetched"]
        except Exception as e:  # noqa: BLE001
            log(f"  WARN: {gender}'s ranking page rejected ({e}); keeping the last good ranks")

    # No usable page: keep the last-known ranks from the previously built members.json,
    # and keep saying which edition they are and when a source last vouched for them. This
    # used to relabel them "last build's ranking", which threw away the one fact a reader
    # could have noticed the staleness by.
    prev = OUT / "members.json"
    if prev.exists():
        try:
            data = json.loads(prev.read_text(encoding="utf-8"))
            key = "mens_rank" if gender == "men" else "womens_rank"
            ranks = {m["name"]: m[key] for m in data.get("members", []) if m.get(key)}
            if ranks:
                return (ranks, data.get(f"ranking_{gender}"),
                        (data.get("ranking_checked") or {}).get(gender))
        except Exception:  # noqa: BLE001
            pass
    return {}, None, None


def build_members() -> tuple[list[dict], dict[str, int], dict]:
    """Return (members, name->id map, metadata)."""
    rows = read_csv(RAW / "fifa_ranking_men.csv", encoding="utf-8")
    snapshot = max(r["rank_date"] for r in rows)
    snap_rows = [r for r in rows if r["rank_date"] == snapshot]

    members: list[dict] = []
    for r in snap_rows:
        raw_name = r["country_full"].strip()
        name = RANKING_ALIASES.get(raw_name, raw_name)
        members.append({
            "name": name,
            "code": r["country_abrv"].strip(),
            "confed": r["confederation"].strip(),
            "mens_rank": int(r["rank"]),
            "womens_rank": None,   # drop-in: data/ranking_women.csv (name,rank)
            "defunct": False,
        })

    # Current FIFA members missing from the (stale) ranking snapshot, e.g. teams that were
    # unranked on the snapshot date. Added with a null rank so they sort last in-confederation.
    extra_path = REF / "members_extra.csv"
    if extra_path.exists():
        have = {m["name"] for m in members}
        added = 0
        for row in read_csv(extra_path):
            if row["name"].strip() in have:
                continue
            members.append({
                "name": row["name"].strip(), "code": row["code"].strip(),
                "confed": row["confed"].strip(), "mens_rank": None,
                "womens_rank": None, "defunct": False,
            })
            added += 1
        log(f"  members_extra.csv: +{added} member(s) absent from the ranking snapshot")

    # Overlay current FIFA rankings (men's + women's). The cnc8 men's rank set above is the
    # offline fallback; the ranking pages (or a drop-in CSV) supply the current numbers.
    names = {m["code"]: m["name"] for m in members}
    men_rank, men_src, men_checked = load_ranking("men", names)
    wom_rank, wom_src, wom_checked = load_ranking("women", names)
    member_names = {m["name"] for m in members}
    for m in members:
        if m["name"] in men_rank:
            m["mens_rank"] = men_rank[m["name"]]
        m["womens_rank"] = wom_rank.get(m["name"])
    log(f"  men's ranking:    {men_src or 'cnc8 snapshot (fallback)'}")
    log(f"  women's ranking:  {wom_src or 'NONE -> women ordered alphabetically in-confed'}")
    for g, rk in (("men", men_rank), ("women", wom_rank)):
        miss = sorted(set(rk) - member_names)
        if miss:
            log(f"  note: {len(miss)} {g}'s ranking names matched no member "
                f"(ignored): {miss[:8]}{' …' if len(miss) > 8 else ''}")

    # Flag emoji per team (blank where no emoji flag exists, e.g. Kosovo, Northern Ireland).
    flags = load_flags()
    unflagged = [m["name"] for m in members if not flags.get(m["code"])]
    for m in members:
        m["flag"] = flags.get(m["code"], "")
    if unflagged:
        log(f"  flags: {len(members) - len(unflagged)}/{len(members)} teams have one "
            f"(no emoji flag for: {', '.join(unflagged)})")

    # File order: confederation, then men's rank (unranked last), then name. The order moves
    # with the rankings; the ids must not, so they come from a file and not from position.
    members.sort(key=lambda m: (CONFED_ORDER.index(m["confed"]),
                                m["mens_rank"] if m["mens_rank"] is not None else 10**9,
                                m["name"]))
    team_ids = load_team_ids()
    missing = [f"{m['name']} ({m['code']})" for m in members if m["code"] not in team_ids]
    if missing:
        raise BuildError(f"no permanent id for {', '.join(missing)}: add each to the end of "
                         f"data/team_ids.csv with the next free number")
    for m in members:
        m["id"] = team_ids[m["code"]]

    name_to_id = {m["name"]: m["id"] for m in members}
    meta = {"confed_snapshot": snapshot, "ranking_men": men_src, "ranking_women": wom_src,
            "ranking_checked": {"men": men_checked, "women": wom_checked}}
    return members, name_to_id, meta


# --- Step 3 + 4: normalise names and aggregate pairs -------------------------
def build_name_resolver(name_to_id: dict[str, int]) -> dict[str, str]:
    """match-data team name -> canonical member name (or itself if not a member)."""
    resolver: dict[str, str] = {}
    # former -> current (martj42 already uses current names, applied for safety)
    for row in read_csv(RAW / "former_names.csv"):
        resolver[row["former"].strip()] = row["current"].strip()
    resolver.update(MATCH_NAME_FIXUPS)
    return resolver


def canonical(name: str, resolver: dict[str, str]) -> str:
    name = name.strip()
    seen = set()
    while name in resolver and name not in seen:
        seen.add(name)
        name = resolver[name]
    return name


def aggregate(results_file: str, resolver: dict[str, str], name_to_id: dict[str, int],
              defunct_ids: dict[str, int]):
    """Aggregate pairwise meetings.
    Returns (member_pairs, defunct_pairs, unmatched, details, tournaments, upcoming).
    `details[(lo, hi)]` is a per-meeting list of [year, goals_lo, goals_hi, tournament_idx]
    (goals from the perspective of the lower-id team); `tournaments` is the interning table;
    `upcoming[(lo, hi)]` is (date, tournament) for a scheduled-but-unplayed member fixture."""
    member_pairs: dict[tuple[int, int], list] = {}
    defunct_pairs: dict[tuple[int, int], list] = {}
    unmatched: dict[str, int] = {}
    details: dict[tuple[int, int], list] = {}
    upcoming: dict[tuple[int, int], tuple] = {}
    tournaments: list[str] = []
    tindex: dict[str, int] = {}

    def t_idx(name: str) -> int:
        if name not in tindex:
            tindex[name] = len(tournaments)
            tournaments.append(name)
        return tindex[name]

    for row in read_csv(RAW / results_file):
        ht = canonical(row["home_team"], resolver)
        at = canonical(row["away_team"], resolver)
        yr = year_of(row["date"])

        def resolve(team):
            if team in name_to_id:
                return name_to_id[team], False
            if team in defunct_ids:
                return defunct_ids[team], True
            unmatched[team] = unmatched.get(team, 0) + 1
            return None, None

        ia, da = resolve(ht)
        ib, db = resolve(at)
        if ia is None or ib is None or ia == ib:
            continue

        # A meeting only counts once it's actually been played. martj42 lists some fixtures in
        # advance (e.g. upcoming World Cup matches) with no score yet; skip those so a scheduled
        # game never lights up the grid as "played". Counting and detail use this same gate, so
        # the grid/tooltip count can never disagree with the click-through match list.
        try:
            hs, as_ = int(row["home_score"]), int(row["away_score"])
        except (ValueError, TypeError):
            if not (da or db):                       # scheduled member-vs-member fixture
                k = (min(ia, ib), max(ia, ib))
                upcoming.setdefault(k, (row["date"], row["tournament"].strip()))
            continue

        key = (min(ia, ib), max(ia, ib))
        bucket = defunct_pairs if (da or db) else member_pairs
        cell = bucket.get(key)
        if cell is None:
            bucket[key] = [1, yr, yr]
        else:
            cell[0] += 1
            if yr is not None:
                cell[1] = yr if cell[1] is None else min(cell[1], yr)
                cell[2] = yr if cell[2] is None else max(cell[2], yr)

        # Per-meeting detail (goals from the lower-id team's perspective).
        g_lo, g_hi = (hs, as_) if ia <= ib else (as_, hs)
        details.setdefault(key, []).append([yr, g_lo, g_hi, t_idx(row["tournament"].strip())])

    return member_pairs, defunct_pairs, unmatched, details, tournaments, upcoming


def pairs_to_json(pairs: dict[tuple[int, int], list]) -> tuple[list, int]:
    out = [[i, j, c, fy, ly] for (i, j), (c, fy, ly) in sorted(pairs.items())]
    max_count = max((p[2] for p in out), default=0)
    return out, max_count


# --- Derived artifacts: slim meeting-years, syndication feed -----------------
def years_payload(pair_years: dict[str, list[int]],
                  undated: dict[str, int] | None = None) -> dict:
    """Delta-encode each pair's meeting years: [firstYear, d1, d2, ...], every d >= 0.

    The frontend needs one thing from the match archive to drive the timeline scrubber -
    "how many times had these two met by year Y" - which is a prefix count over this list.
    Shipping just the years, delta-encoded, is a fraction of the size of matches_*.json,
    so the scrubber no longer blocks on a multi-hundred-KB download. `undated` carries the
    handful of meetings whose source row has no parseable date, so the client can say
    "+N undated" rather than silently disagreeing with the matrix total."""
    pairs = {}
    for key, ys in pair_years.items():
        ys = sorted(y for y in ys if y is not None)
        if not ys:
            continue
        enc = [ys[0]]
        enc.extend(b - a for a, b in zip(ys, ys[1:]))
        pairs[key] = enc
    return {"encoding": "delta", "pairs": pairs,
            "undated": {k: v for k, v in (undated or {}).items() if v}}


def write_years(gender: str, details: dict[tuple[int, int], list]) -> int:
    """docs/data/years_<gender>.json from the per-meeting detail."""
    pair_years, undated = {}, {}
    for (lo, hi), meetings in details.items():
        key = f"{lo},{hi}"
        pair_years[key] = [m[0] for m in meetings if m[0] is not None]
        n_undated = sum(1 for m in meetings if m[0] is None)
        if n_undated:
            undated[key] = n_undated
    payload = years_payload(pair_years, undated)
    (OUT / f"years_{gender}.json").write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return sum(len(v) for v in payload["pairs"].values())


def build_feed_items(members: list[dict], upcoming: dict, today: str,
                     limit: int = 60) -> list[dict]:
    """Upcoming FIFAGami as feed items: pairs of nations that have never met, with a
    fixture on the calendar. Soonest first, past fixtures dropped."""
    by_id = {m["id"]: m for m in members}
    items = []
    for gender in ("men", "women"):
        for row in upcoming.get(gender, []):
            lo, hi, when, comp = row[0], row[1], row[2], row[3]
            a, b = by_id.get(lo), by_id.get(hi)
            if not a or not b or when < today:
                continue
            label = "men's" if gender == "men" else "women's"
            link = f"{SITE_URL}?view=fixtures&g={gender}&up=1&pair={lo},{hi}"
            items.append({
                "guid": f"fifagami-{gender}-{lo}-{hi}-{when}",
                "gender": gender,
                "date": when,
                "competition": comp,
                "title": f"{a['name']} v {b['name']} - first ever {label} meeting",
                "url": link,
                "text": (f"{a['name']} and {b['name']} have never played a {label} "
                         f"international against each other. They are scheduled to meet "
                         f"for the first time on {when} ({comp})."),
            })
    items.sort(key=lambda it: (it["date"], it["title"]))
    return items[:limit]


def write_feeds(members: list[dict], upcoming: dict, generated: str) -> int:
    """docs/feed.json (JSON Feed 1.1) + docs/feed.xml (RSS 2.0).

    Every item is a fixture between two nations that have never met. `guid` is stable per
    pair+date, so a reader shows an entry once, when the fixture first appears on the
    calendar - which is exactly the thing worth being notified about. Publication date is
    the build date (when this entry was published); the kick-off date is in the title."""
    docs = ROOT / "docs"
    items = build_feed_items(members, upcoming, date.today().isoformat())
    title = "FIFAGami - first-ever international meetings"
    desc = ("Scheduled fixtures between national teams that have never played each other, "
            "from FIFAGami.")
    pub = f"{generated}T00:00:00Z"

    docs.joinpath("feed.json").write_text(json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "title": title,
        "home_page_url": SITE_URL,
        "feed_url": SITE_URL + "feed.json",
        "description": desc,
        "items": [{
            "id": it["guid"],
            "url": it["url"],
            "title": it["title"],
            "content_text": it["text"],
            "date_published": pub,
            "tags": [it["gender"], it["competition"]],
        } for it in items],
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    rss_items = "".join(
        "    <item>\n"
        f"      <title>{xml_escape(it['title'])}</title>\n"
        f"      <link>{xml_escape(it['url'])}</link>\n"
        f"      <guid isPermaLink=\"false\">{xml_escape(it['guid'])}</guid>\n"
        f"      <pubDate>{rfc822(generated)}</pubDate>\n"
        f"      <category>{xml_escape(it['competition'])}</category>\n"
        f"      <description>{xml_escape(it['text'])}</description>\n"
        "    </item>\n" for it in items)
    docs.joinpath("feed.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{xml_escape(title)}</title>\n"
        f"    <link>{xml_escape(SITE_URL)}</link>\n"
        f"    <description>{xml_escape(desc)}</description>\n"
        "    <language>en</language>\n"
        f'    <atom:link href="{xml_escape(SITE_URL)}feed.xml" rel="self" '
        'type="application/rss+xml"/>\n'
        f"    <lastBuildDate>{rfc822(generated)}</lastBuildDate>\n"
        f"{rss_items}"
        "  </channel>\n"
        "</rss>\n", encoding="utf-8")
    return len(items)


def rfc822(iso_day: str) -> str:
    """YYYY-MM-DD -> RFC 822 date, which is what RSS pubDate wants."""
    d = datetime.strptime(iso_day, "%Y-%m-%d")
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    return (f"{days[d.weekday()]}, {d.day:02d} {months[d.month - 1]} {d.year} "
            f"00:00:00 +0000")


# --- Derived artifact: the fact strip -----------------------------------------
# The grid answers "have these two ever played?" but it opens on a number, and a number
# is not a reason to keep reading. These are the lines worth repeating, computed from the
# archives so they cannot go stale, each one pointing at the view that proves it.
def build_facts(members: list[dict], matrices: dict, details: dict) -> list[dict]:
    by_id = {m["id"]: m for m in members}
    ids = [m["id"] for m in members]
    n = len(ids)
    possible = n * (n - 1) // 2

    counts = {g: {(p[0], p[1]): p[2] for p in matrices[g]["pairs"]} for g in ("men", "women")}
    first_year = {g: {(p[0], p[1]): p[3] for p in matrices[g]["pairs"]} for g in ("men", "women")}
    key = lambda a, b: (min(a, b), max(a, b))
    name = lambda i: by_id[i]["name"]

    opponents = {g: {i: set() for i in ids} for g in ("men", "women")}
    for g in ("men", "women"):
        for a, b in counts[g]:
            opponents[g][a].add(b)
            opponents[g][b].add(a)

    # One-offs, Near misses, Connect and the single-team page all read the two archives
    # together, so a fact that links to one of them has to count the same way. Quoting the
    # men's figure over a combined list is how "Canada and Sweden have never played" came to
    # link to a page their thirteen women's meetings had rightly kept them off.
    total = {k: counts["men"].get(k, 0) + counts["women"].get(k, 0)
             for k in counts["men"].keys() | counts["women"].keys()}
    met = {i: opponents["men"][i] | opponents["women"][i] for i in ids}

    facts: list[dict] = []

    def add(stat, text, url, archive="men", never=()):
        """never: pairs this fact asserts have not played, as [id, id].

        Recorded rather than left implied in the prose: these claims expire the moment two
        teams finally meet, and tests/test_build.py re-checks them against the archive on
        every build. Parsing the sentence instead would be guesswork."""
        facts.append({"stat": stat, "text": text, "url": url, "archive": archive,
                      "never": [[min(a, b), max(a, b)] for a, b in never]})

    # 1. Elite pairs that have never met. The rank cut is arbitrary; the point is that
    #    these are teams everyone has heard of.
    CUT = 40
    elite = [m for m in members if (m["mens_rank"] or 999) <= CUT]
    unmet = []
    for i, a in enumerate(elite):
        for b in elite[i + 1:]:
            if key(a["id"], b["id"]) not in counts["men"]:
                unmet.append((a["mens_rank"] + b["mens_rank"], a, b))
    if unmet:
        unmet.sort(key=lambda t: t[0])
        _, a, b = unmet[0]
        add(str(len(unmet)),
            f"pairs of top-{CUT} men's teams have never played each other. "
            f"{a['name']} are ranked {a['mens_rank']} in the world and {b['name']} "
            f"{b['mens_rank']}, and they have never met.",
            f"?pair={min(a['id'], b['id'])},{max(a['id'], b['id'])}",
            never=[(a["id"], b["id"])])

    # 2. The oldest fixture that happened once and never again.
    ones = sorted((first_year[g][k], k, g) for k, c in total.items() if c == 1
                  for g in ("men", "women") if k in counts[g])
    if ones:
        year, k, g = ones[0]
        detail = details[g].get(f"{k[0]},{k[1]}") or []
        score = ""
        if len(detail) == 1 and len(detail[0]) >= 3:
            score = f" It finished {detail[0][1]}-{detail[0][2]}."
        add(str(year),
            f"{name(k[0])} played {name(k[1])}, and neither has played the other since."
            f"{score} It is the oldest fixture in international football still waiting on "
            f"a rematch.",
            "?view=oneoffs", archive="both")

    # 3. How many pairs have met exactly once, ever.
    add(f"{len(ones):,}",
        "pairings have been played exactly once in the history of the game, men's and "
        "women's together. One match, no rematch.",
        "?view=oneoffs", archive="both")

    # 4. Degrees of separation. Most of the grid is empty and the graph is still tiny.
    adj = met
    diameter, longest = 0, None
    for src in ids:
        dist = {src: 0}
        queue = deque([src])
        while queue:
            u = queue.popleft()
            for v in adj[u]:
                if v not in dist:
                    dist[v] = dist[u] + 1
                    if dist[v] > diameter:
                        diameter, longest = dist[v], (src, v)
                    queue.append(v)
    if longest:
        # The bound on its own is abstract. Walk it: the team with the fewest opponents to
        # the best-ranked team it has never played, which is the version people repeat.
        lonely = min(ids, key=lambda i: len(adj[i]))
        never = [i for i in ids
                 if i != lonely and i not in adj[lonely] and by_id[i]["mens_rank"]]
        if never:
            target = min(never, key=lambda i: by_id[i]["mens_rank"])
            chain = _shortest_chain(adj, lonely, target)
            if chain:
                hops = len(chain) - 1
                via = ", which has played ".join(name(i) for i in chain[1:])
                add(str(hops),
                    f"matches separate {name(lonely)} from {name(target)}, the number "
                    f"{by_id[target]['mens_rank']} team in the world. They have never met. "
                    f"But {name(lonely)} has played {via}. No two national teams anywhere "
                    f"are more than {diameter} such steps apart.",
                    f"?view=path&path={lonely},{target}",
                    archive="both", never=[(lonely, target)])

    # 5. The loneliest team in the archive.
    lonely = min(ids, key=lambda i: len(met[i]))
    add(str(len(met[lonely])),
        f"countries is the complete list of opponents {name(lonely)} has faced since its "
        f"first international, men's or women's. The other {n - 1 - len(met[lonely])} FIFA "
        f"members it has never played.",
        f"?teams={lonely}", archive="both")

    # 6. The most-played fixture in the world.
    top = sorted(counts["men"].items(), key=lambda kv: -kv[1])
    if top:
        k, c = top[0]
        add(f"{c:,}",
            f"meetings between {name(k[0])} and {name(k[1])} since "
            f"{first_year['men'][k]} — the most-played fixture in international football.",
            f"?pair={k[0]},{k[1]}")

    # 7. The most-played fixture nobody outside it talks about: the highest count with
    #    neither side in UEFA or CONMEBOL.
    loud = {"UEFA", "CONMEBOL"}
    for k, c in top:
        if by_id[k[0]]["confed"] not in loud and by_id[k[1]]["confed"] not in loud:
            # Counts tie near the top of this list, so rank it by band rather than by
            # position: "5th" would reshuffle between two teams on the same number.
            ahead = sum(1 for _, other in top if other > c) + 1
            band = next(b for b in ("five", "ten", "twenty", "fifty")
                        if ahead <= {"five": 5, "ten": 10, "twenty": 20, "fifty": 50}[b])
            add(f"{c:,}",
                f"meetings between {name(k[0])} and {name(k[1])} since "
                f"{first_year['men'][k]}, which puts it among the {band} most-played "
                f"fixtures in international football and makes it the most-played outside "
                f"Europe and South America.",
                f"?pair={k[0]},{k[1]}")
            break

    # 8. Never met, despite sharing most of a fixture list.
    near = []
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if key(a, b) in total:
                continue
            shared = len(met[a] & met[b])
            if shared >= 60:
                near.append((shared, a, b))
    if near:
        # Ties break the way renderMisses() breaks them, so this is the pair on top there.
        near.sort(key=lambda t: (-t[0], by_id[t[1]]["confed"] != by_id[t[2]]["confed"],
                                 name(t[1])))
        shared, a, b = near[0]
        add(str(shared),
            f"opponents are on both {name(a)}'s and {name(b)}'s record. The two have "
            f"never played each other, men or women.",
            "?view=misses", archive="both", never=[(a, b)])

    # 9. The women's archive is a much emptier grid.
    w_played = len(counts["women"])
    add(f"{100 * w_played / possible:.0f}%",
        f"of the {possible:,} possible women's international pairings have ever been "
        f"played, against {100 * len(counts['men']) / possible:.0f}% of the men's. The "
        f"women's grid is mostly still blank.",
        "?g=women", archive="women")

    # 10. Members with no women's international at all.
    none_w = sorted(name(i) for i in ids if not opponents["women"][i])
    if none_w:
        add(str(len(none_w)),
            "FIFA members have never played a women's international at all: "
            + ", ".join(none_w[:-1]) + f" and {none_w[-1]}.",
            "?g=women", archive="women")

    return facts


def _shortest_chain(adj: dict, a: int, b: int) -> list[int]:
    """Breadth-first path between two teams through matches actually played."""
    if a == b:
        return [a]
    prev = {a: None}
    queue = deque([a])
    while queue:
        u = queue.popleft()
        for v in adj[u]:
            if v in prev:
                continue
            prev[v] = u
            if v == b:
                path = [v]
                while prev[path[-1]] is not None:
                    path.append(prev[path[-1]])
                return path[::-1]
            queue.append(v)
    return []


def write_facts() -> int:
    """Read the built artifacts back and write docs/data/facts.json."""
    members = json.loads((OUT / "members.json").read_text(encoding="utf-8"))["members"]
    matrices = {g: json.loads((OUT / f"matrix_{g}.json").read_text(encoding="utf-8"))
                for g in ("men", "women")}
    details = {g: json.loads((OUT / f"matches_{g}.json").read_text(encoding="utf-8"))["pairs"]
               for g in ("men", "women")}
    facts = build_facts(members, matrices, details)
    (OUT / "facts.json").write_text(
        json.dumps({"facts": facts}, ensure_ascii=False), encoding="utf-8")
    return len(facts)


# --- Derived artifact: the social copy in index.html ---------------------------
# The share card is regenerated from the data every refresh. The meta description sat next
# to it quoting a count somebody typed in by hand, which goes wrong the moment two teams
# play. These four tags are written from the archives instead.
def social_copy(members: list[dict], played: int, possible: int,
                played_women: int) -> dict[tuple[str, str], str]:
    n = len(members)
    return {
        ("name", "description"):
            f"A Scorigami-style grid of every international football fixture. Every FIFA "
            f"nation is a row and a column, with the men's game above the diagonal and the "
            f"women's below it. Of the {possible:,} possible pairings between the {n} "
            f"members, {played:,} have been played by men and {played_women:,} by women.",
        ("property", "og:description"):
            f"Every FIFA nation is a row and a column, the men's game above the diagonal "
            f"and the women's below it: {played:,} fixtures played against {played_women:,}.",
        ("name", "twitter:description"):
            f"Every FIFA nation is a row and a column, the men's game above the diagonal "
            f"and the women's below it: {played:,} fixtures played against {played_women:,}.",
        # Alt text describes the picture, which is mostly the red — and now unmistakably
        # more of it below the diagonal than above. Accuracy for a screen reader beats
        # matching the headline's framing.
        ("property", "og:image:alt"):
            f"A {n} by {n} grid of international football fixtures, split down the "
            f"diagonal: the men's record above it, the women's below. Red marks a pairing "
            f"the two teams have never played and grey one they have. Most of the grid is "
            f"red, and far more of the women's half than the men's.",
    }


def stamp_index_html() -> int:
    """Write the live figures into docs/index.html's social copy. Returns tags rewritten."""
    path = ROOT / "docs" / "index.html"
    html = path.read_text(encoding="utf-8")
    members = json.loads((OUT / "members.json").read_text(encoding="utf-8"))["members"]
    n = len(members)
    possible = n * (n - 1) // 2
    played = len(json.loads((OUT / "matrix_men.json").read_text(encoding="utf-8"))["pairs"])
    played_women = len(
        json.loads((OUT / "matrix_women.json").read_text(encoding="utf-8"))["pairs"])

    written = 0
    for (attr, key), text in social_copy(members, played, possible, played_women).items():
        if '"' in text:
            raise SystemExit(f"social copy for {key} contains a quote; it goes in an attribute")
        pattern = rf'(<meta {attr}="{re.escape(key)}" content=")[^"]*(")'
        html, count = re.subn(pattern, lambda m: m.group(1) + text + m.group(2), html)
        if count != 1:
            raise SystemExit(f"expected exactly one <meta {attr}=\"{key}\"> in index.html, "
                             f"found {count}")
        written += count
    path.write_text(html, encoding="utf-8")
    return written


# --- Validation --------------------------------------------------------------
class BuildError(AssertionError):
    """An artifact is wrong enough that it must not be published."""


def validate_artifacts(out: Path = OUT, docs: Path | None = None) -> list[str]:
    """Check the built artifacts hang together. Raises BuildError on anything that would
    ship a broken or misleading site; returns a list of non-fatal notes.

    This runs at the end of every build AND in tests/test_build.py, so the daily
    auto-refresh cannot quietly commit a site built from a source that changed shape."""
    docs = docs or out.parent
    notes: list[str] = []

    def need(cond, msg):
        if not cond:
            raise BuildError(msg)

    def load(path: Path):
        need(path.exists(), f"{path.name} is missing")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise BuildError(f"{path.name} is not valid JSON: {e}") from e

    members_doc = load(out / "members.json")
    members = members_doc.get("members", [])
    need(len(members) >= 200, f"expected ~211 current members, got {len(members)}")
    team_ids = load_team_ids()
    need(all(team_ids.get(m["code"]) == m["id"] for m in members),
         "member ids must be the permanent ones in data/team_ids.csv")
    need(len({m["name"] for m in members}) == len(members), "duplicate member names")
    for key in ("confederation_order", "data_through", "generated"):
        need(members_doc.get(key), f"members.json is missing {key}")
    confeds = set(members_doc["confederation_order"])
    bad_confed = sorted({m["confed"] for m in members} - confeds)
    need(not bad_confed, f"members with an unknown confederation: {bad_confed}")
    for g in ("men", "women"):
        through = members_doc["data_through"].get(g, "")
        need(len(through) == 10 and through[4] == "-",
             f"data_through.{g} should be an ISO date, got {through!r}")
    flagged = sum(1 for m in members if m.get("flag"))
    need(flagged >= len(members) - 5,
         f"only {flagged}/{len(members)} members carry a flag - check data/iso2.csv")

    defunct = load(out / "defunct.json")
    ids = {m["id"] for m in members} | {m["id"] for m in defunct.get("members", [])}

    for g in ("men", "women"):
        matrix = load(out / f"matrix_{g}.json")
        need(matrix["pairs"], f"matrix_{g}.json has no pairs")
        need(matrix["max_count"] == max(p[2] for p in matrix["pairs"]),
             f"matrix_{g}.json max_count disagrees with its pairs")
        # The match detail spans both layers, so pair-level checks do too: current members
        # live in matrix_<g>.json, teams with no modern successor in defunct.json.
        pairs = matrix["pairs"] + defunct.get(f"pairs_{g}", [])
        seen = set()
        for i, j, c, fy, ly in pairs:
            need(i in ids and j in ids, f"matrix_{g}: pair ({i},{j}) references an unknown team")
            need(i < j, f"matrix_{g}: pair ({i},{j}) is not stored low-id-first")
            need((i, j) not in seen, f"matrix_{g}: duplicate pair ({i},{j})")
            seen.add((i, j))
            need(c >= 1, f"matrix_{g}: pair ({i},{j}) has a non-positive count")
            need(fy is None or ly is None or fy <= ly,
                 f"matrix_{g}: pair ({i},{j}) has firstYear after lastYear")

        counts = {f"{i},{j}": c for i, j, c, _, _ in pairs}
        firsts = {f"{i},{j}": fy for i, j, _, fy, _ in pairs}
        years = load(out / f"years_{g}.json")
        need(years.get("encoding") == "delta", f"years_{g}.json is not delta-encoded")
        undated = years.get("undated", {})
        for key, enc in years["pairs"].items():
            need(key in counts, f"years_{g}: pair {key} is absent from the matrix")
            need(all(d >= 0 for d in enc[1:]), f"years_{g}: pair {key} has a negative delta")
            need(len(enc) + undated.get(key, 0) == counts[key],
                 f"years_{g}: pair {key} has {len(enc)} dated + "
                 f"{undated.get(key, 0)} undated meetings, matrix says {counts[key]}")
            need(enc[0] == firsts[key],
                 f"years_{g}: pair {key} starts at {enc[0]}, matrix firstYear is {firsts[key]}")
        missing_years = set(counts) - set(years["pairs"]) - set(undated)
        need(not missing_years,
             f"years_{g}: {len(missing_years)} played pairs have no meeting years")

        matches = load(out / f"matches_{g}.json")
        need(set(matches["pairs"]) == set(counts),
             f"matches_{g}.json and matrix_{g}.json cover different pairs")
        n_t = len(matches["tournaments"])
        for key, lst in matches["pairs"].items():
            need(len(lst) == counts[key], f"matches_{g}: pair {key} has the wrong meeting count")
            for _yr, _a, _b, ti in lst:
                need(0 <= ti < n_t, f"matches_{g}: pair {key} has a bad tournament index")

        played = {f"{i},{j}" for i, j, _, _, _ in matrix["pairs"]}
        upcoming = load(out / "upcoming.json")
        for lo, hi, when, _comp in upcoming.get(g, []):
            need(lo in ids and hi in ids, f"upcoming {g}: ({lo},{hi}) references an unknown team")
            need(f"{lo},{hi}" not in played,
                 f"upcoming {g}: ({lo},{hi}) is listed as a first meeting but has already met")
            need(len(when) == 10, f"upcoming {g}: ({lo},{hi}) has a malformed date {when!r}")
        if not upcoming.get(g):
            h = (upcoming.get("sources") or {}).get(g) or {}
            notes.append(
                f"upcoming.json has no {g}'s fixtures "
                f"(ESPN: {h.get('failed', '?')}/{h.get('requests', '?')} requests failed, "
                f"{h.get('events', '?')} events; martj42 listed {h.get('martj42', '?')}). "
                f"The fixture feed is dead until a source answers.")

    feed = load(docs / "feed.json")
    need(feed.get("version", "").startswith("https://jsonfeed.org/"),
         "feed.json is not a JSON Feed")
    need(len({it["id"] for it in feed["items"]}) == len(feed["items"]),
         "feed.json has duplicate item ids")
    rss = (docs / "feed.xml")
    need(rss.exists(), "feed.xml is missing")
    head = rss.read_text(encoding="utf-8")[:64]
    need(head.startswith("<?xml"), "feed.xml does not start with an XML declaration")
    return notes


# --- Derived-only rebuild (no network) ---------------------------------------
def derive_only() -> int:
    """Regenerate just the artifacts that are pure functions of what is already in
    docs/data: the flag column on members.json, years_*.json, and the feeds. Useful for
    iterating on the frontend (or on this file) without re-downloading ~60 MB of sources."""
    log("[derive] Regenerating derived artifacts from docs/data (no network)...")
    members_doc = json.loads((OUT / "members.json").read_text(encoding="utf-8"))
    flags = load_flags()
    for m in members_doc["members"]:
        m["flag"] = flags.get(m["code"], "")
    (OUT / "members.json").write_text(
        json.dumps(members_doc, ensure_ascii=False), encoding="utf-8")
    log(f"  members.json: flags for "
        f"{sum(1 for m in members_doc['members'] if m['flag'])} teams")

    for g in ("men", "women"):
        matches = json.loads((OUT / f"matches_{g}.json").read_text(encoding="utf-8"))
        details = {tuple(int(x) for x in k.split(",")): v for k, v in matches["pairs"].items()}
        n = write_years(g, details)
        kb = (OUT / f"years_{g}.json").stat().st_size / 1024
        mkb = (OUT / f"matches_{g}.json").stat().st_size / 1024
        log(f"  years_{g}.json: {n} dated meetings, {kb:.0f} KB "
            f"(vs {mkb:.0f} KB for the full match detail)")

    upcoming = json.loads((OUT / "upcoming.json").read_text(encoding="utf-8"))
    generated = members_doc.get("generated") or date.today().isoformat()
    n_feed = write_feeds(members_doc["members"], upcoming, generated)
    log(f"  feed.json + feed.xml: {n_feed} upcoming first-ever meetings")

    log(f"  facts.json: {write_facts()} facts")
    log(f"  index.html: {stamp_index_html()} social meta tags restamped")

    for note in validate_artifacts():
        log(f"  note: {note}")
    log("\nDerived artifacts OK.")
    return 0


# --- Main --------------------------------------------------------------------
def fixture_source_problems(out: Path = OUT) -> list[str]:
    """Which fixture sources have stopped answering. Empty list means all is well.

    The first version of this asked whether the upcoming list was empty, which confuses two
    different things. ESPN going dark is a breakage. A calendar with no first-ever meetings
    on it is just football: the men's list emptied the day after the November 2026 window,
    with ESPN healthily reporting 112 scheduled fixtures, none of them between two nations
    that had never met. That rang the alarm every day for eighteen days, and the noise
    buried a real failure when it finally arrived.

    So the question is whether the source answered, not whether the answer was interesting.
    fixtureSourcesDown() in app.js decides the same thing for the page; keep them agreed."""
    up = json.loads((out / "upcoming.json").read_text(encoding="utf-8"))
    sources = up.get("sources") or {}
    bad = []
    for g in ("men", "women"):
        h = sources.get(g)
        if h is None:
            # An artifact written before source health was recorded. Fall back to the old,
            # blunter signal rather than pass something we cannot actually examine.
            if not up.get(g):
                bad.append(f"{g}: no fixtures, and no source record to say why")
            continue
        answered = h.get("requests", 0) - h.get("failed", 0)
        if (answered and h.get("events")) or h.get("martj42"):
            continue
        bad.append(
            f"{g}: nothing came back. ESPN answered {answered}/{h.get('requests', '?')} "
            f"requests" + (f" (failures: {h['why']})" if h.get("why") else "")
            + f" and returned {h.get('events', '?')} events; martj42 listed "
              f"{h.get('martj42', '?')} fixtures in advance.")
    return bad


def check_fixture_sources(out: Path = OUT) -> int:
    """Exit non-zero when a fixture source has stopped answering. Returns an exit code.

    The data is committed before this runs. The point is not to block the refresh — the
    match archives should keep flowing whatever ESPN is doing — it is to turn the run red
    so the failure notification fires."""
    up = json.loads((out / "upcoming.json").read_text(encoding="utf-8"))
    bad = fixture_source_problems(out)
    for line in bad:
        # A workflow annotation, so the reason survives into the run summary and the API.
        print(f"::error title=Upcoming fixtures have no source::{line}", flush=True)
    if bad:
        log("  The site still builds; the fixture feed, the Upcoming highlight and the "
            "RSS/JSON feeds are empty until a source answers again.")
        return 1

    sources = up.get("sources") or {}
    for g in ("men", "women"):
        h = sources.get(g) or {}
        if up.get(g):
            continue
        # Worth saying out loud, but not worth waking anybody: between windows this is
        # simply what the calendar looks like.
        log(f"  note: no {g}'s first-ever meetings scheduled. The source is answering "
            f"({h.get('events', '?')} events, {h.get('fixtures', '?')} scheduled fixtures) "
            f"— none of them between two nations that have never met.")
    log(f"  fixture sources OK: men {len(up.get('men', []))}, "
        f"women {len(up.get('women', []))}")
    return 0


def ranking_source_problems(out: Path = OUT, today: date | None = None) -> list[str]:
    """Which FIFA rankings are being carried forward because their source stopped answering."""
    doc = json.loads((out / "members.json").read_text(encoding="utf-8"))
    built = date.fromisoformat(doc["generated"])
    bad = []
    for g in ("men", "women"):
        asked = (doc.get("ranking_checked") or {}).get(g)
        if not asked:
            continue                                 # a hand-kept file; nothing to answer
        days = ((today or built) - date.fromisoformat(asked)).days
        if days > 1:
            bad.append(f"{g}: no answer from the ranking source since {asked} ({days} days). "
                       f"The site is still showing {doc.get(f'ranking_{g}')}. Fix the source, "
                       f"or supply the ranks by hand in data/ranking_{g}.csv.")
    return bad


def check_ranking_sources(out: Path = OUT, today: date | None = None) -> int:
    """Warn on every run that is carrying old rankings, and fail one run a week.

    Rankings come out every month or so and stale ones still order the grid sensibly, so
    this is slower-burning than a dead fixture feed. Failing daily for as long as it took to
    find a new source would bury any other failure, which has happened here before. Mondays
    only keeps it from being forgotten without doing that."""
    today = today or date.today()
    bad = ranking_source_problems(out, today)
    fail = bool(bad) and today.weekday() == 0
    for line in bad:
        print(f"::{'error' if fail else 'warning'} title=FIFA rankings are stale::{line}",
              flush=True)
    if not bad:
        log("  ranking sources OK")
    return 1 if fail else 0


def main() -> int:
    if "--check-fixtures" in sys.argv:
        return check_fixture_sources()
    if "--check-rankings" in sys.argv:
        return check_ranking_sources()
    if "--derive" in sys.argv:
        return derive_only()

    log("[1/6] Downloading sources...")
    download_sources(force="--refresh" in sys.argv)
    download_rankings(force="--refresh" in sys.argv)

    log("[2/6] Building canonical member table...")
    members, name_to_id, rmeta = build_members()
    log(f"  {len(members)} current FIFA members")

    log("[3/6] Resolving defunct teams present in match data...")
    resolver = build_name_resolver(name_to_id)
    # Assign defunct ids in a separate high range so they never collide with members.
    defunct_present = []
    for name in DEFUNCT_CONFED:
        defunct_present.append(name)
    defunct_ids = {name: 100000 + i for i, name in enumerate(defunct_present)}

    log("[4/6] Aggregating pairwise meetings...")
    men_pairs, men_def, men_unmatched, men_details, men_tourn, men_up = aggregate(
        "results_men.csv", resolver, name_to_id, defunct_ids)
    wom_pairs, wom_def, wom_unmatched, wom_details, wom_tourn, wom_up = aggregate(
        "results_women.csv", resolver, name_to_id, defunct_ids)

    men_json, men_max = pairs_to_json(men_pairs)
    wom_json, wom_max = pairs_to_json(wom_pairs)

    # Defunct members actually referenced in either archive.
    used_def = {i for k in (men_def | wom_def) for i in k if i >= 100000}
    id_to_defname = {v: k for k, v in defunct_ids.items()}
    defunct_members = [
        {"id": did, "name": id_to_defname[did], "code": "",
         "confed": DEFUNCT_CONFED[id_to_defname[did]],
         "mens_rank": None, "womens_rank": None, "defunct": True}
        for did in sorted(used_def)
    ]
    men_def_json, _ = pairs_to_json(men_def)
    wom_def_json, _ = pairs_to_json(wom_def)

    log("[5/6] Writing JSON artifacts...")
    OUT.mkdir(parents=True, exist_ok=True)
    generated = datetime.now().strftime("%Y-%m-%d")
    data_through = {"men": latest_match_date("results_men.csv"),
                    "women": latest_match_date("results_women.csv")}

    (OUT / "members.json").write_text(json.dumps({
        "generated": generated,
        "confederation_order": CONFED_ORDER,
        "ranking_men": rmeta["ranking_men"],
        "ranking_women": rmeta["ranking_women"],
        "ranking_checked": rmeta["ranking_checked"],
        "confed_snapshot": rmeta["confed_snapshot"],
        "data_through": data_through,
        "members": members,
    }, ensure_ascii=False), encoding="utf-8")

    (OUT / "matrix_men.json").write_text(json.dumps({
        "metric": "matches", "max_count": men_max, "pairs": men_json,
    }, ensure_ascii=False), encoding="utf-8")

    (OUT / "matrix_women.json").write_text(json.dumps({
        "metric": "matches", "max_count": wom_max, "pairs": wom_json,
    }, ensure_ascii=False), encoding="utf-8")

    (OUT / "defunct.json").write_text(json.dumps({
        "members": defunct_members,
        "pairs_men": men_def_json,
        "pairs_women": wom_def_json,
    }, ensure_ascii=False), encoding="utf-8")

    # Per-meeting detail, lazy-loaded by the frontend only when a cell is first clicked.
    def write_matches(gender: str, details: dict, tournaments: list) -> int:
        ykey = lambda m: (m[0] is None, m[0] if m[0] is not None else 0)   # null years last
        pairs = {f"{lo},{hi}": sorted(v, key=ykey) for (lo, hi), v in details.items()}
        (OUT / f"matches_{gender}.json").write_text(json.dumps({
            "tournaments": tournaments, "pairs": pairs,
        }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        return sum(len(v) for v in details.values())
    n_men = write_matches("men", men_details, men_tourn)
    n_wom = write_matches("women", wom_details, wom_tourn)

    # Slim per-pair meeting years. The timeline scrubber needs only "how many by year Y",
    # so it loads this instead of the full match detail.
    y_men = write_years("men", men_details)
    y_wom = write_years("women", wom_details)

    # Upcoming FIFAGami: scheduled fixtures between members who have NEVER met, from
    # martj42's own advance listings merged with ESPN's scoreboard (which lists games much
    # further out, incl. women's). We emit every such fixture (with its date) and let the
    # client filter by the browser's current date, so the highlight stays accurate between
    # rebuilds. Sorted soonest-first.
    def merge_espn(upcoming: dict, gender: str) -> tuple[dict, int, list, dict]:
        espn, health = fetch_espn_fixtures(gender)
        health["martj42"] = len(upcoming)          # what the archive listed in advance
        added, unknown = 0, []
        for (na, nb), (dt, comp) in espn.items():
            ia, ib = name_to_id.get(na), name_to_id.get(nb)
            if ia is None or ib is None:
                unknown.extend(n for n, i in ((na, ia), (nb, ib)) if i is None)
                continue
            key = (min(ia, ib), max(ia, ib))
            if key not in upcoming or dt < upcoming[key][0]:
                if key not in upcoming:
                    added += 1
                upcoming[key] = (dt, comp)
        return upcoming, added, sorted(set(unknown)), health

    men_up, men_added, men_unk, men_health = merge_espn(men_up, "men")
    wom_up, wom_added, wom_unk, wom_health = merge_espn(wom_up, "women")
    log(f"  ESPN merge: +{men_added} men's, +{wom_added} women's fixtures beyond martj42")
    for g, unk in (("men", men_unk), ("women", wom_unk)):
        if unk:
            log(f"  note: ESPN {g} names not matching a member (ignored): "
                f"{unk[:8]}{' …' if len(unk) > 8 else ''}")

    def upcoming_gami(upcoming: dict, played: dict) -> list:
        out = [[lo, hi, d, t] for (lo, hi), (d, t) in upcoming.items() if (lo, hi) not in played]
        return sorted(out, key=lambda r: r[2])
    upcoming_json = {"men": upcoming_gami(men_up, men_pairs),
                     "women": upcoming_gami(wom_up, wom_pairs),
                     # How the two sources actually fared. Without it an empty calendar and
                     # a dead feed are the same file, and the site cannot tell the visitor
                     # which one it is looking at.
                     "sources": {"men": men_health, "women": wom_health}}
    (OUT / "upcoming.json").write_text(json.dumps(upcoming_json, ensure_ascii=False),
                                       encoding="utf-8")

    # Syndication: the same upcoming first-ever meetings as a JSON Feed + RSS, so the
    # project can notify rather than wait to be visited.
    n_feed = write_feeds(members, upcoming_json, generated)

    # The lines worth repeating, derived from the archives just written so they refresh
    # with the data instead of being hand-maintained prose that quietly goes wrong.
    n_facts = write_facts()
    n_meta = stamp_index_html()

    # --- Report ---
    log("")
    log(f"  members:          {len(members)}")
    log(f"  men's pairs:      {len(men_json):>6}  (max meetings {men_max})")
    log(f"  women's pairs:    {len(wom_json):>6}  (max meetings {wom_max})")
    log(f"  defunct members:  {len(defunct_members)}  -> {[m['name'] for m in defunct_members]}")
    log(f"  match data through:  men {data_through['men']}  |  women {data_through['women']}")
    log(f"  ranking (men):    {rmeta['ranking_men']}")
    log(f"  ranking (women):  {rmeta['ranking_women']}")
    mm_kb = (OUT / "matches_men.json").stat().st_size / 1024
    mw_kb = (OUT / "matches_women.json").stat().st_size / 1024
    ym_kb = (OUT / "years_men.json").stat().st_size / 1024
    yw_kb = (OUT / "years_women.json").stat().st_size / 1024
    log(f"  match detail (lazy-loaded on click): "
        f"men {n_men} meetings / {mm_kb:.0f} KB, women {n_wom} / {mw_kb:.0f} KB")
    log(f"  meeting years (lazy-loaded for the scrubber): "
        f"men {y_men} / {ym_kb:.0f} KB, women {y_wom} / {yw_kb:.0f} KB")
    log(f"  feed.json + feed.xml: {n_feed} upcoming first-ever meetings")
    log(f"  facts.json: {n_facts} facts")
    log(f"  index.html: {n_meta} social meta tags restamped")
    id_to_name = {m["id"]: m["name"] for m in members}
    log(f"  upcoming FIFAGami (scheduled first meetings): "
        f"men {len(upcoming_json['men'])}, women {len(upcoming_json['women'])}")
    for lo, hi, d, t in upcoming_json["men"][:12]:
        log(f"      {d}  {id_to_name[lo]} – {id_to_name[hi]}  ({t})")

    # Validation. Anything that would publish a broken or misleading site raises here,
    # before the caller (the daily refresh workflow) gets a chance to commit it.
    if men_max < 100:
        raise BuildError(f"most-played men's pair has only {men_max} meetings - "
                         "Argentina-Uruguay et al should exceed 100; the source looks wrong")
    for note in validate_artifacts():
        log(f"  note: {note}")
    log("  validation: artifacts OK")
    id_to_name = {m["id"]: m["name"] for m in members}
    top = max(men_json, key=lambda p: p[2])
    log(f"  most-played men's pair: {id_to_name[top[0]]} - {id_to_name[top[1]]} "
        f"({top[2]} meetings, {top[3]}-{top[4]})")

    # Unmatched (non-member, non-curated-defunct) teams — top 25 by appearances.
    merged_unmatched: dict[str, int] = {}
    for d in (men_unmatched, wom_unmatched):
        for k, v in d.items():
            merged_unmatched[k] = merged_unmatched.get(k, 0) + v
    log("")
    log(f"  unmatched teams (excluded as non-FIFA / other): {len(merged_unmatched)}")
    for name, cnt in sorted(merged_unmatched.items(), key=lambda x: -x[1])[:25]:
        log(f"      {cnt:>5}  {name}")

    log("\nDone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

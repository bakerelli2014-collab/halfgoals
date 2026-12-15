"""Half Goals updater.

Downloads this season's results (with half-time scores) and the upcoming
fixtures for the English leagues from football-data.co.uk (free, no key),
stores them in halfgoals.db (SQLite), works out the chance of a goal in each
half, both teams to score and over 1.5/2.5/3.5 goals for each upcoming match, and writes data.js for index.html to show.

Run it by double-clicking run.bat (or: python update.py).
Uses only Python's built-in modules, so nothing extra to install.
"""
import csv
import io
import json
import math
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "halfgoals.db")
SETTINGS_PATH = os.path.join(HERE, "settings.ini")
OUT_PATH = os.path.join(HERE, "data.js")
BASE = "https://www.football-data.co.uk"

# football-data.co.uk division codes
LEAGUES = [
    ("E0", "Premier League", "England"),
    ("E1", "Championship", "England"),
    ("E2", "League One", "England"),
    ("E3", "League Two", "England"),
    ("EC", "National League", "England"),
    ("SC0", "Premiership", "Scotland"),
    ("SC1", "Championship", "Scotland"),
    ("SC2", "League One", "Scotland"),
    ("SC3", "League Two", "Scotland"),
    ("D1", "Bundesliga", "Germany"),
    ("D2", "2. Bundesliga", "Germany"),
    ("SP1", "La Liga", "Spain"),
    ("SP2", "Segunda", "Spain"),
    ("I1", "Serie A", "Italy"),
    ("I2", "Serie B", "Italy"),
    ("F1", "Ligue 1", "France"),
    ("F2", "Ligue 2", "France"),
    ("N1", "Eredivisie", "Netherlands"),
    ("B1", "Pro League", "Belgium"),
    ("P1", "Primeira Liga", "Portugal"),
    ("T1", "Super Lig", "Turkey"),
    ("G1", "Super League", "Greece"),
]
# Extra leagues: football-data.co.uk only has full-time scores for these, so they are
# used for both teams to score and the over-goals markets, not the half-goal ones.
EXTRA = [
    ("AUT", "Bundesliga", "Austria"), ("DNK", "Superliga", "Denmark"), ("NOR", "Eliteserien", "Norway"),
    ("SWE", "Allsvenskan", "Sweden"), ("POL", "Ekstraklasa", "Poland"), ("SWZ", "Super League", "Switzerland"),
    ("IRL", "Premier Division", "Ireland"), ("FIN", "Veikkausliiga", "Finland"), ("ROU", "Liga 1", "Romania"),
    ("RUS", "Premier League", "Russia"), ("USA", "MLS", "USA"), ("BRA", "Serie A", "Brazil"),
    ("ARG", "Liga Profesional", "Argentina"), ("MEX", "Liga MX", "Mexico"), ("JPN", "J1 League", "Japan"),
    ("CHN", "Super League", "China"),
]
K = 10  # smoothing: teams are pulled towards the league average until they have played plenty of games


def load_settings():
    """Reads season and days_ahead from settings.ini; both optional."""
    vals = {}
    if os.path.exists(SETTINGS_PATH):
        with open(SETTINGS_PATH, encoding="utf-8-sig", errors="ignore") as f:
            for raw in f.read().splitlines():
                line = raw.strip()
                if "=" in line and not line.startswith(("#", ";", "[")):
                    k, v = line.split("=", 1)
                    vals[k.strip().lower()] = v.strip()
    try:
        season = int(vals.get("season", 2026))
        days = int(vals.get("days_ahead", 14))
    except ValueError:
        sys.exit("In settings.ini, season and days_ahead must be plain numbers.")
    return season, days


def download(url):
    """Returns the file's text. Falls back to Windows' built-in curl if Python can't verify the site."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "HalfGoals/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        sys.exit("Could not download %s (%s)" % (url, e))
    except urllib.error.URLError as e:
        try:
            out = subprocess.run(["curl", "-s", "-S", "-L", "-w", "\n%{http_code}", url],
                                 capture_output=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired):
            sys.exit("Could not download %s (%s)" % (url, e))
        if out.returncode != 0:
            sys.exit("Could not download %s (%s)" % (url, out.stderr.decode(errors="ignore").strip() or e))
        raw, _, code = out.stdout.rpartition(b"\n")
        if code.strip() == b"404":
            return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def rows(text):
    if not text:
        return []
    return [r for r in csv.DictReader(io.StringIO(text)) if r.get("HomeTeam")]


def parse_when(date, time):
    date = (date or "").strip()
    d = None
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            d = datetime.strptime(date, fmt)
            break
        except ValueError:
            pass
    if not d:
        return None
    t = (time or "").strip() or "15:00"
    try:
        hh, mm = t.split(":")[:2]
        d = d.replace(hour=int(hh), minute=int(mm))
    except ValueError:
        pass
    return d


def num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def db():
    con = sqlite3.connect(DB_PATH)
    cols = [r[1] for r in con.execute("PRAGMA table_info(matches)")]
    if cols and "league" not in cols:  # old test version of the database: start fresh
        con.executescript("DROP TABLE IF EXISTS predictions; DROP TABLE IF EXISTS matches;"
                          "DROP TABLE IF EXISTS teams; DROP TABLE IF EXISTS leagues;")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS leagues (
            code TEXT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS teams (
            name TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS matches (
            id TEXT PRIMARY KEY,               -- league|date|home team
            league TEXT NOT NULL REFERENCES leagues(code),
            season INTEGER NOT NULL,
            kickoff TEXT NOT NULL,             -- UK time, YYYY-MM-DDTHH:MM
            home TEXT NOT NULL REFERENCES teams(name),
            away TEXT NOT NULL REFERENCES teams(name),
            ht_home INTEGER, ht_away INTEGER,  -- half-time score (empty until played)
            ft_home INTEGER, ft_away INTEGER); -- full-time score
        CREATE INDEX IF NOT EXISTS ix_matches_league ON matches(league, season);
        CREATE TABLE IF NOT EXISTS predictions (
            match_id TEXT PRIMARY KEY REFERENCES matches(id),
            xg_1h REAL, xg_2h REAL, p_1h INTEGER, p_2h INTEGER,
            calculated TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS picks (      -- every market's chance, saved before kick-off
            match_id TEXT PRIMARY KEY, league TEXT, kickoff TEXT, home TEXT, away TEXT,
            p_each INTEGER, btts INTEGER, o15 INTEGER, o25 INTEGER, o35 INTEGER,
            ht_home INTEGER, ht_away INTEGER, ft_home INTEGER, ft_away INTEGER);
        """
    )
    return con


def save_match(con, code, season, r, played):
    when = parse_when(r.get("Date"), r.get("Time"))
    if not when:
        return
    home, away = r["HomeTeam"].strip(), r["AwayTeam"].strip()
    ko = when.strftime("%Y-%m-%dT%H:%M")
    mid = "%s|%s|%s" % (code, ko[:10], home)
    for t in (home, away):
        con.execute("INSERT OR IGNORE INTO teams VALUES (?)", (t,))
    if played:
        vals = [num(r.get(c)) for c in ("HTHG", "HTAG", "FTHG", "FTAG")]
        if None in vals:
            return
        con.execute("INSERT OR REPLACE INTO matches VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (mid, code, season, ko, home, away, *vals))
    else:
        # don't overwrite a result we already have
        con.execute("INSERT OR IGNORE INTO matches VALUES (?,?,?,?,?,?,NULL,NULL,NULL,NULL)",
                    (mid, code, season, ko, home, away))


def team_stats(con, code, season):
    """Goals scored/conceded per game in each half, per team, plus league averages."""
    res = con.execute(
        """SELECT home, away, ht_home, ht_away, ft_home, ft_away FROM matches
           WHERE league=? AND season=? AND ft_home IS NOT NULL""", (code, season)).fetchall()
    s, tot = {}, [0, 0]
    for h, a, hh, ha, fh, fa in res:
        h2, a2 = fh - hh, fa - ha  # second-half goals
        for t, f1, c1, f2, c2 in ((h, hh, ha, h2, a2), (a, ha, hh, a2, h2)):
            x = s.setdefault(t, [0, 0, 0, 0, 0])
            x[0] += 1; x[1] += f1; x[2] += c1; x[3] += f2; x[4] += c2
        tot[0] += hh + ha
        tot[1] += h2 + a2
    n = len(res)
    avg = [tot[0] / (2 * n), tot[1] / (2 * n)] if n else [0.55, 0.75]
    return s, [max(v, 0.05) for v in avg], n


def expected(s, avg, home, away):
    out = []
    for half in (0, 1):
        a = avg[half]

        def rate(team, col):
            t = s.get(team, [0, 0, 0, 0, 0])
            g = t[0]
            per = t[col] / g if g else a
            return (g * per + K * a) / (g + K)

        sc, cc = (1, 2) if half == 0 else (3, 4)
        out.append((rate(home, sc) * rate(away, cc) / a, rate(away, sc) * rate(home, cc) / a))
    halves = [h + w for h, w in out]
    teams = [out[0][0] + out[1][0], out[0][1] + out[1][1]]  # full-match expected goals: home, away
    return halves, teams


OVER25_COLS = {  # football-data.co.uk column names for over 2.5 goals odds
    "b365": ("B365>2.5",), "ps": ("P>2.5", "PC>2.5"), "max": ("Max>2.5", "BbMx>2.5"), "avg": ("Avg>2.5", "BbAv>2.5")}


def over25_odds(r):
    out = {}
    for key, cols in OVER25_COLS.items():
        for c in cols:
            try:
                v = float((r.get(c) or "").strip())
            except ValueError:
                continue
            if v > 1:
                out[key] = v
                break
    return out


def fixture_id(code, r):
    when = parse_when(r.get("Date"), r.get("Time"))
    if not when:
        return None
    return "%s|%s|%s" % (code, when.strftime("%Y-%m-%d"), r["HomeTeam"].strip())


def per_game(s, team):
    """Games played, then goals scored/conceded per game: 1st half scored, 1st conceded, 2nd scored, 2nd conceded."""
    t = s.get(team, [0, 0, 0, 0, 0])
    g = t[0]
    return [g] + [round(t[i] / g, 2) if g else None for i in range(1, 5)]


def pois_cdf(lam, k):
    p = c = math.exp(-lam)
    for i in range(1, k + 1):
        p *= lam / i
        c += p
    return c


def market_chances(xg, tg):
    """Same sums as the web page, so the saved picks match what the site showed."""
    h, a = tg
    t = h + a
    out = {"btts": round((1 - math.exp(-h)) * (1 - math.exp(-a)) * 100),
           "o15": round((1 - pois_cdf(t, 1)) * 100), "o25": round((1 - pois_cdf(t, 2)) * 100),
           "o35": round((1 - pois_cdf(t, 3)) * 100), "each": None}
    if xg:
        out["each"] = round((1 - math.exp(-xg[0])) * (1 - math.exp(-xg[1])) * 100)
    return out


def save_pick(con, mid, league, ko, h, a, ch, now):
    """Keep the last prediction made before kick-off."""
    if datetime.strptime(ko, "%Y-%m-%dT%H:%M") <= now:
        return
    con.execute("""INSERT INTO picks (match_id, league, kickoff, home, away, p_each, btts, o15, o25, o35)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(match_id) DO UPDATE SET kickoff=excluded.kickoff, p_each=excluded.p_each,
                   btts=excluded.btts, o15=excluded.o15, o25=excluded.o25, o35=excluded.o35""",
                (mid, league, ko, h, a, ch["each"], ch["btts"], ch["o15"], ch["o25"], ch["o35"]))


MARKETS = [("each", "Goal each half"), ("btts", "Both teams score"), ("o15", "Over 1.5"),
           ("o25", "Over 2.5"), ("o35", "Over 3.5")]


def landed(key, r):
    hh, ha, fh, fa = r["ht_home"], r["ht_away"], r["ft_home"], r["ft_away"]
    if fh is None:
        return None
    if key == "each":
        if hh is None:
            return None
        return (hh + ha) > 0 and (fh + fa - hh - ha) > 0
    if key == "btts":
        return fh > 0 and fa > 0
    return (fh + fa) >= {"o15": 2, "o25": 3, "o35": 4}[key]


def history(con, today, days=7):
    """How each day's lists did, for the last few days that have results."""
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM picks WHERE kickoff < ? ORDER BY kickoff", (today,))]
    con.row_factory = None
    by_day = {}
    for r in rows:
        by_day.setdefault(r["kickoff"][:10], []).append(r)
    out = []
    for d in sorted(by_day, reverse=True):
        fx = by_day[d]
        if not any(r["ft_home"] is not None for r in fx):
            continue

        def leg(r, key):
            sc = None if r["ft_home"] is None else "%s-%s" % (r["ft_home"], r["ft_away"])
            if key == "each" and r["ht_home"] is not None:
                sc += " (HT %s-%s)" % (r["ht_home"], r["ht_away"])
            return {"home": r["home"], "away": r["away"], "league": r["league"], "kickoff": r["kickoff"][11:16],
                    "m": key, "p": r["p_each"] if key == "each" else r[key], "won": landed(key, r), "score": sc}

        lists = []
        each = sorted([r for r in fx if r["p_each"] is not None], key=lambda r: -r["p_each"])[:12]
        lists.append({"id": "each", "name": "Goal in each half top %d" % len(each), "legs": [leg(r, "each") for r in each]})
        best = []
        for r in fx:
            c = [(r["p_each"] if k == "each" else r[k], k) for k, _ in MARKETS if (r["p_each"] if k == "each" else r[k]) is not None]
            if c:
                best.append((max(c), r))
        best.sort(key=lambda x: -x[0][0])
        acca = [leg(r, c[1]) for c, r in best[:8]]
        if any(r["o15"] is not None for r in fx):  # days before the other markets existed have no acca
            lists.append({"id": "acca", "name": "%d-fold acca" % len(acca), "acca": True, "legs": acca})
        o15 = sorted([r for r in fx if r["o15"] is not None and r["o15"] <= 80], key=lambda r: -r["o15"])[:15]
        lists.append({"id": "o15acca", "name": "Over 1.5 %d-fold (bonus-friendly)" % len(o15), "acca": True,
                      "legs": [leg(r, "o15") for r in o15]})
        for k, name in MARKETS[1:]:
            top = sorted([r for r in fx if r[k] is not None], key=lambda r: -r[k])[:10]
            lists.append({"id": k, "name": "%s top %d" % (name, len(top)), "legs": [leg(r, k) for r in top]})
        lists = [l for l in lists if len(l["legs"]) >= (2 if l.get("acca") else 1)]
        out.append({"day": d, "lists": lists})
        if len(out) >= days:
            break
    return out


def soft_download(url):
    """Like download(), but returns None instead of stopping the whole update."""
    try:
        return download(url)
    except SystemExit:
        print("  (couldn't download %s, skipping)" % url)
        return None


def any_rows(text):
    if not text:
        return []
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        r = {(k or "").strip().lstrip("\ufeff"): (v or "").strip() for k, v in r.items()}
        if (r.get("Home") or r.get("HomeTeam")) and (r.get("Away") or r.get("AwayTeam")):
            out.append(r)
    return out


def pick(r, *names):
    for n in names:
        if r.get(n):
            return r[n]
    return ""


def extra_leagues(today, until, con=None, now=None):
    out = []
    print("Downloading extra-league fixtures...")
    fx_rows = any_rows(soft_download(BASE + "/new_league_fixtures.csv"))
    for code, name, country in EXTRA:
        try:
            rs = any_rows(soft_download("%s/new/%s.csv" % (BASE, code)))
            played, future = [], []
            for r in rs:
                when = parse_when(r.get("Date"), r.get("Time"))
                if not when:
                    continue
                hg, ag = num(pick(r, "HG", "FTHG")), num(pick(r, "AG", "FTAG"))
                row = (when, pick(r, "Home", "HomeTeam"), pick(r, "Away", "AwayTeam"), hg, ag, r)
                (played if hg is not None and ag is not None else future).append(row)
            if not played:
                print("%s %s: no results" % (country, name))
                continue
            if con is not None:  # fill in results for picks we saved earlier
                for when, h, a, hg, ag, _ in played:
                    con.execute("UPDATE picks SET ft_home=?, ft_away=? WHERE match_id=?",
                                (hg, ag, "X%s|%s|%s" % (code, when.strftime("%Y-%m-%d"), h)))
            # use the latest season; if it has barely started, add the one before
            seasons = {}
            for row in played:
                seasons.setdefault(row[5].get("Season", ""), []).append(row)
            order = sorted(seasons, key=lambda k: max(x[0] for x in seasons[k]), reverse=True)
            use = list(seasons[order[0]])
            if len(use) < 40 and len(order) > 1:
                use += seasons[order[1]]
            st, goals = {}, 0
            for when, h, a, hg, ag, _ in use:
                for t, f_, c_ in ((h, hg, ag), (a, ag, hg)):
                    x = st.setdefault(t, [0, 0, 0])
                    x[0] += 1; x[1] += f_; x[2] += c_
                goals += hg + ag
            n = len(use)
            avg = max(goals / (2 * n), 0.2)

            def rate(team, col):
                t = st.get(team, [0, 0, 0])
                g = t[0]
                per = t[col] / g if g else avg
                return (g * per + K * avg) / (g + K)

            fixtures = {}
            for r in fx_rows:
                if pick(r, "Country").lower() != country.lower():
                    continue
                when = parse_when(r.get("Date"), r.get("Time"))
                if when:
                    fixtures[(when.strftime("%Y-%m-%d"), pick(r, "Home", "HomeTeam"))] = (when, pick(r, "Home", "HomeTeam"), pick(r, "Away", "AwayTeam"), r)
            for when, h, a, _, _, r in future:
                fixtures.setdefault((when.strftime("%Y-%m-%d"), h), (when, h, a, r))
            lg = {"id": "X" + code, "name": name, "country": country, "played": n, "ftonly": True,
                  "avg": [round(avg * 2, 2)], "fixtures": []}
            for when, h, a, r in sorted(fixtures.values(), key=lambda x: x[0]):
                ko = when.strftime("%Y-%m-%dT%H:%M")
                if ko[:10] < today or when.timestamp() > until:
                    continue
                th = rate(h, 1) * rate(a, 2) / avg
                ta = rate(a, 1) * rate(h, 2) / avg
                pg = lambda t: [st.get(t, [0])[0]] + ([round(st[t][1] / st[t][0], 2), round(st[t][2] / st[t][0], 2)] if st.get(t) else [None, None])
                if con is not None:
                    save_pick(con, "X%s|%s|%s" % (code, ko[:10], h), country + " · " + name, ko, h, a,
                              market_chances(None, [round(th, 3), round(ta, 3)]), now)
                lg["fixtures"].append({"kickoff": ko, "home": h, "away": a,
                                       "tg": [round(th, 3), round(ta, 3)], "st": [pg(h), pg(a)],
                                       "games": [st.get(h, [0])[0], st.get(a, [0])[0]],
                                       "o25": over25_odds(r) or None})
            out.append(lg)
            print("%s %s: %d results used, %d upcoming fixtures" % (country, name, n, len(lg["fixtures"])))
        except Exception as e:  # never let one extra league break the site
            print("%s %s: skipped (%s)" % (country, name, e))
    return out


def main():
    season, days = load_settings()
    code_season = "%02d%02d" % (season % 100, (season + 1) % 100)  # 2026 -> 2627
    con = db()

    for code, name, country in LEAGUES:
        con.execute("INSERT OR REPLACE INTO leagues VALUES (?,?)", (code, name))
        print("Downloading %s %s results..." % (country, name))
        res = rows(download("%s/mmz4281/%s/%s.csv" % (BASE, code_season, code)))
        for r in res:
            save_match(con, code, season, r, played=True)
        print("  %d results" % len(res))

    print("Downloading upcoming fixtures...")
    fx = rows(download(BASE + "/fixtures.csv"))
    codes = {c for c, _, _ in LEAGUES}
    mine = []
    odds = {}
    for r in fx:
        div = (r.get("Div") or r.get("﻿Div") or "").strip()
        if div in codes:
            mine.append(r)
            save_match(con, div, season, r, played=False)
            o = over25_odds(r)
            fid = fixture_id(div, r)
            if o and fid:
                odds[fid] = o
    print("  %d fixtures in your leagues" % len(mine))
    con.commit()

    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    until = now.timestamp() + days * 86400
    site = {"updated": now.strftime("%a %d %b %Y, %H:%M"), "season": season, "leagues": []}
    for code, name, country in LEAGUES:
        s, avg, played = team_stats(con, code, season)
        lg = {"id": code, "name": name, "country": country, "played": played,
              "avg": [round(avg[0] * 2, 2), round(avg[1] * 2, 2)], "fixtures": []}
        for mid, ko, h, a in con.execute(
                """SELECT id, kickoff, home, away FROM matches
                   WHERE league=? AND season=? AND ft_home IS NULL AND kickoff>=?
                   ORDER BY kickoff""", (code, season, today)).fetchall():
            if datetime.strptime(ko, "%Y-%m-%dT%H:%M").timestamp() > until:
                continue
            e, tg = expected(s, avg, h, a)
            p = [round((1 - math.exp(-x)) * 100) for x in e]
            con.execute("INSERT OR REPLACE INTO predictions VALUES (?,?,?,?,?,?)",
                        (mid, e[0], e[1], p[0], p[1], now.isoformat()))
            save_pick(con, mid, country + " · " + name, ko, h, a,
                      market_chances([round(e[0], 2), round(e[1], 2)], [round(tg[0], 3), round(tg[1], 3)]), now)
            lg["fixtures"].append({"kickoff": ko, "home": h, "away": a,
                                   "xg": [round(e[0], 2), round(e[1], 2)], "p": p,
                                   "tg": [round(tg[0], 3), round(tg[1], 3)],
                                   "st": [per_game(s, h), per_game(s, a)],
                                   "o25": odds.get(mid),
                                   "games": [s.get(h, [0])[0], s.get(a, [0])[0]]})
        site["leagues"].append(lg)
        print("%s %s: %d results used, %d upcoming fixtures" % (country, name, played, len(lg["fixtures"])))
    # older games predicted before this feature: we still know their goal-in-each-half chance
    con.execute("""INSERT OR IGNORE INTO picks (match_id, league, kickoff, home, away, p_each)
                   SELECT p.match_id, l.code, m.kickoff, m.home, m.away,
                          CAST(ROUND(p.p_1h * p.p_2h / 100.0) AS INTEGER)
                   FROM predictions p JOIN matches m ON m.id=p.match_id JOIN leagues l ON l.code=m.league
                   WHERE m.kickoff >= ?""", (datetime.fromtimestamp(now.timestamp() - 10 * 86400).strftime("%Y-%m-%d"),))
    # results for main-league picks come from the matches table
    con.execute("""UPDATE picks SET ht_home=(SELECT ht_home FROM matches m WHERE m.id=picks.match_id),
                   ht_away=(SELECT ht_away FROM matches m WHERE m.id=picks.match_id),
                   ft_home=(SELECT ft_home FROM matches m WHERE m.id=picks.match_id),
                   ft_away=(SELECT ft_away FROM matches m WHERE m.id=picks.match_id)
                   WHERE match_id NOT LIKE 'X%'""")
    names = {c: co + " · " + n for c, n, co in LEAGUES}
    for c, label in names.items():
        con.execute("UPDATE picks SET league=? WHERE league=?", (label, c))
    con.commit()
    try:
        site["leagues"] += extra_leagues(today, until, con, now)
        con.commit()
    except Exception as e:
        print("Extra leagues skipped (%s)" % e)
    try:
        site["history"] = history(con, today)
    except Exception as e:
        print("Results history skipped (%s)" % e)
    con.close()

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write("window.HALFGOALS = " + json.dumps(site, ensure_ascii=False) + ";\n")
    print("\nDone. Your site is opening now.")


if __name__ == "__main__":
    main()

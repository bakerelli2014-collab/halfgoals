"""Half Goals updater.

Downloads this season's results (with half-time scores) and the upcoming
fixtures for the English leagues from football-data.co.uk (free, no key),
stores them in halfgoals.db (SQLite), works out the chance of a goal in each
half, both teams to score and over 1.5/2.5/3.5 goals for each upcoming match, and writes data.js for index.html to show.

Run it by double-clicking run.bat (or: python update.py).
Uses only Python's built-in modules, so nothing extra to install.
"""
import csv
import difflib
import re
import unicodedata
import io
import json
import math
import os
import sqlite3
import subprocess
import sys
import http.client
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
    ("USA", "MLS", "USA"), ("BRA", "Serie A", "Brazil"),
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
        with urllib.request.urlopen(req, timeout=40) as r:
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
    except (OSError, http.client.HTTPException) as e:  # e.g. the site stopped answering half way through
        sys.exit("Could not download %s (%s)" % (url, e))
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
    have = {r[1] for r in con.execute("PRAGMA table_info(picks)")}
    for col in ("lead_h INTEGER", "lead_a INTEGER", "lead_hp REAL", "lead_ap REAL",  # chance and price to take the lead
                "led_home INTEGER", "led_away INTEGER",                              # what happened
                "c10 INTEGER", "corners INTEGER",
                "o15p REAL",                                                         # bookies' over 1.5 price (estimate)
                "up_h INTEGER", "up_a INTEGER", "pay_h INTEGER", "pay_a INTEGER",    # 2 Up: goes 2 ahead / bet pays
                "win_hp REAL", "win_ap REAL", "g2_h INTEGER", "g2_a INTEGER",        # match odds, team scores 2+
                "up2_home INTEGER", "up2_away INTEGER"):                                   # 10+ corners chance, actual corners
        if col.split()[0] not in have:
            con.execute("ALTER TABLE picks ADD COLUMN " + col)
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


def half_fix(con, code, season, avg):
    """How much more (or less) often each half has a goal in this league than the basic maths says.
    Returns a boost to add to each half's expected goals. Small samples are pulled towards no change."""
    res = con.execute("""SELECT ht_home + ht_away, ft_home + ft_away - ht_home - ht_away FROM matches
                         WHERE league=? AND season=? AND ft_home IS NOT NULL AND ht_home IS NOT NULL""",
                      (code, season)).fetchall()
    n, out = len(res), []
    for half in (0, 1):
        pois0 = math.exp(-2 * avg[half])  # chance of a goalless half the basic way
        real0 = sum(1 for r in res if r[half] == 0) / n if n else pois0
        k = ((n * real0 + 100 * pois0) / (n + 100)) / pois0
        out.append(-math.log(max(k, 0.5)))
    return out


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


def odds_1x2(r):
    """Home/draw/away prices from a football-data fixtures row (Bet365 first, then the market average)."""
    for cols in (("B365H", "B365D", "B365A"), ("AvgH", "AvgD", "AvgA"), ("PSH", "PSD", "PSA"), ("MaxH", "MaxD", "MaxA")):
        try:
            v = [float((r.get(c) or "").strip()) for c in cols]
        except ValueError:
            continue
        if min(v) > 1:
            return v
    return None


# ---------- team to take the lead ("one goal up"): does the team go a goal ahead at any point? ----------
LEAD_MARGIN = 1.07  # typical bookies' cut, used to estimate their "one goal up" price


def pois_list(lam, n=13):
    out = [math.exp(-lam)]
    for i in range(1, n):
        out.append(out[-1] * lam / i)
    return out


def lead_chance(mine, other):
    """Chance a team is ahead at some point in the match. If it finishes with i goals to j, and the goals
    come in a random order, the chance it was ever in front is i/(j+1), or certain if i is bigger than j."""
    a, b = pois_list(mine), pois_list(other)
    return sum(x * y * min(1.0, i / (j + 1)) for i, x in enumerate(a) for j, y in enumerate(b))


def bookie_goals(o12, o25, total):
    """Works back from the bookies' match odds (and over 2.5 price) to the goals they expect from each side."""
    inv = [1 / x for x in o12]
    gap = (inv[0] - inv[2]) / sum(inv)  # home win chance minus away win chance, their cut removed
    if o25:
        price = o25.get("b365") or o25.get("avg") or o25.get("ps") or o25.get("dk") or o25.get("max")
        if price and price > 1:
            want, lo, hi = min(0.95, 1 / price / 1.06), 0.3, 8.0
            for _ in range(40):
                mid = (lo + hi) / 2
                lo, hi = (mid, hi) if 1 - pois_cdf(mid, 2) < want else (lo, mid)
            total = (lo + hi) / 2
    lo, hi = 0.02, 0.98  # home side's share of the goals
    for _ in range(30):
        mid = (lo + hi) / 2
        h, a = pois_list(total * mid), pois_list(total * (1 - mid))
        g = sum(x * y * ((i > j) - (i < j)) for i, x in enumerate(h) for j, y in enumerate(a))
        lo, hi = (mid, hi) if g < gap else (lo, mid)
    return total * lo, total * (1 - lo)


def home_edge(home_goals, away_goals, games):
    """How much home advantage is worth in this league (1.0 = none); small samples lean on the usual figure."""
    t = home_goals + away_goals
    return (2 * home_goals + 200 * 1.12) / (t + 200) if games else 1.12


def lead_info(tg, edge, o12, o25, weight=0.5):
    """[home chance, away chance, bookies' home price, bookies' away price] for taking the lead.
    Our stats are averaged with what the bookies' match odds say; prices are estimates, None without odds."""
    h, a = tg[0] * edge, tg[1] * (2 - edge)
    ph, pa = lead_chance(h, a), lead_chance(a, h)
    prices = [None, None]
    if o12:
        bh, ba = bookie_goals(o12, o25, h + a)
        qh, qa = lead_chance(bh, ba), lead_chance(ba, bh)
        ph, pa = ph * (1 - weight) + qh * weight, pa * (1 - weight) + qa * weight
        prices = [round(max(1.01, 1 / (q * LEAD_MARGIN)), 2) for q in (qh, qa)]
    return [round(ph * 100), round(pa * 100)] + prices


def team_info(tg, edge, o12, o25, weight=0.5):
    """2 Up and team goals. up = goes two goals ahead at some point, pay = the 2 Up bet wins (goes two ahead or
    wins the match), g2 = scores 2 or more, win = the real match odds. Same averaging with the bookies as lead_info."""
    sets = [(tg[0] * edge, tg[1] * (2 - edge), 1.0)]
    if o12:
        bh, ba = bookie_goals(o12, o25, sets[0][0] + sets[0][1])
        sets = [(*sets[0][:2], 1 - weight), (bh, ba, weight)]
    out = {"up": [0, 0], "pay": [0, 0], "g2": [0, 0]}
    for h, a, w in sets:
        for s, (mine, other) in enumerate(((h, a), (a, h))):
            x, y = pois_list(mine), pois_list(other)
            for i, pi in enumerate(x):
                if i < 2:  # needs two goals to go two up, but 1-0 still wins the bet
                    out["pay"][s] += w * pi * (y[0] if i == 1 else 0)
                    continue
                out["g2"][s] += w * pi
                for j, pj in enumerate(y):
                    # goals in a random order: chance a side finishing i-j was ever two ahead
                    up = 1.0 if i - j >= 2 else math.comb(i + j, j + 2) / math.comb(i + j, i)
                    out["up"][s] += w * pi * pj * up
                    out["pay"][s] += w * pi * pj * (1.0 if i > j else up)
    out = {k: [round(v * 100) for v in vals] for k, vals in out.items()}
    out["win"] = [o12[0], o12[2]] if o12 else None
    return out


def book_o15(o):
    """Bookies' over 1.5 price worked out from their over 2.5 price (same sums as the web page)."""
    d = (o or {}).get("b365") or (o or {}).get("avg") or (o or {}).get("ps") or (o or {}).get("dk")
    if not d or d <= 1:
        return None
    want, lo, hi = min(0.97, 1 / d / 1.06), 0.05, 8.0
    for _ in range(50):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if 1 - pois_cdf(mid, 2) < want else (lo, mid)
    return round(1 / min(0.99, (1 - pois_cdf((lo + hi) / 2, 1)) * 1.06), 3)


def up2_from_score(r):
    """Did each side go two ahead? From half-time and full-time scores only: 1 yes, 0 no, None can't tell."""
    hh, ha, fh, fa = r
    if fh is None or fa is None:
        return None, None

    def one(f, c, hf, hc):
        if f - c >= 2 or (hf is not None and hf - hc >= 2):
            return 1
        return 0 if f < 2 else None
    return one(fh, fa, hh, ha), one(fa, fh, ha, hh)


def lead_from_score(r):
    """Did each side go ahead? From half-time and full-time scores only: 1 yes, 0 no, None can't tell."""
    hh, ha, fh, fa = r
    if fh is None or fa is None:
        return None, None

    def one(f, c, hf, hc):
        if f > c or (hf is not None and hf > hc):
            return 1
        return 0 if f == 0 else None
    return one(fh, fa, hh, ha), one(fa, fh, ha, hh)


# ---------- corners: ten or more in the match ----------
CORNER_LEAGUES = {"E0", "E1", "E2", "E3", "EC", "D1", "SP1", "I1", "F1"}  # English and the big leagues


def corner_stats(results):
    """Corners won and conceded per team this season, plus the average per team per game."""
    st, tot, n = {}, 0, 0
    for r in results:
        h, a = num(r.get("HC")), num(r.get("AC"))
        if h is None or a is None:
            continue
        for t, f, c in ((r["HomeTeam"].strip(), h, a), (r["AwayTeam"].strip(), a, h)):
            x = st.setdefault(t, [0, 0, 0])
            x[0] += 1; x[1] += f; x[2] += c
        tot += h + a
        n += 1
    return (st, tot / (2 * n)) if n >= 20 else None


def corner_chance(stats, home, away):
    """(chance of 10+ corners, expected corners), or None if we have no corner numbers for either side."""
    if not stats or home not in stats[0] or away not in stats[0]:
        return None
    st, avg = stats
    rate = lambda t, col: (st[t][col] + K * avg) / (st[t][0] + K)
    exp = rate(home, 1) * rate(away, 2) / avg + rate(away, 1) * rate(home, 2) / avg
    size = exp / 0.15  # corners vary a bit more than plain chance, so use a slightly wider spread
    p = c = (size / (size + exp)) ** size
    for i in range(1, 10):
        p *= (size + i - 1) / i * exp / (size + exp)
        c += p
    return round((1 - c) * 100), round(exp, 1)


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


def save_pick(con, mid, league, ko, h, a, ch, now, lead=None, c10=None, ex=None, o15p=None):
    """Keep the last prediction made before kick-off."""
    if datetime.strptime(ko, "%Y-%m-%dT%H:%M") <= now:
        return
    con.execute("""INSERT INTO picks (match_id, league, kickoff, home, away, p_each, btts, o15, o25, o35)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(match_id) DO UPDATE SET kickoff=excluded.kickoff, p_each=excluded.p_each,
                   btts=excluded.btts, o15=excluded.o15, o25=excluded.o25, o35=excluded.o35""",
                (mid, league, ko, h, a, ch["each"], ch["btts"], ch["o15"], ch["o25"], ch["o35"]))
    con.execute("UPDATE picks SET lead_h=?, lead_a=?, lead_hp=?, lead_ap=?, c10=COALESCE(?, c10) WHERE match_id=?",
                (*(lead or [None] * 4), c10, mid))
    if ex:
        con.execute("""UPDATE picks SET up_h=?, up_a=?, pay_h=?, pay_a=?, g2_h=?, g2_a=?, win_hp=?, win_ap=?, o15p=?
                       WHERE match_id=?""", (*ex["up"], *ex["pay"], *ex["g2"], *(ex["win"] or [None, None]), o15p, mid))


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


ACCA_KEYS = ("o25", "btts", "o35", "each")
ACCA_LOW = {"o25": 55, "btts": 55, "o35": 45, "each": 55}  # over 3.5 is priced around evens, so it gets a lower bar
ACCA_HIGH = 62  # about 6/10


def acca_val(r, k):
    return r["p_each"] if k == "each" else r[k]


def mixed_acca(fx, day="9999"):
    """Value 8-fold, same rules as the web page. 2 per league, 3 at most on a quiet day; one leg per match;
    one goal-in-each-half leg (it gets no William Hill bonus) unless there's nothing better to reach eight.
    Days before 2027 keep the rules they had then."""
    if day < "2027-01-01":
        return acca_try(fx, 2, ("each", "o25", "btts"), {}, 58, 8)
    legs = []
    for cap in (2, 3):
        legs = acca_try(fx, cap, ACCA_KEYS, ACCA_LOW, ACCA_HIGH, 1)
        if len(legs) == 8:
            return legs
    # still short? good legs first, then shorter prices, weaker legs last; still 3 per league at most
    used, per, extra = {r["match_id"] for r, _ in legs}, {}, []
    for r, _ in legs:
        per[r["league"]] = per.get(r["league"], 0) + 1
    for i, k in enumerate(ACCA_KEYS):
        for r in fx:
            p = acca_val(r, k)
            if p is not None:
                g = 1 if p > ACCA_HIGH else 2 if p < ACCA_LOW[k] else 0
                extra.append((g, p if g == 1 else -p, r["kickoff"], r["home"], i, k, r))
    for *_, k, r in sorted(extra, key=lambda x: x[:5]):
        if len(legs) < 8 and r["match_id"] not in used and per.get(r["league"], 0) < 3:
            used.add(r["match_id"])
            per[r["league"]] = per.get(r["league"], 0) + 1
            legs.append((r, k))
    return sorted(legs, key=lambda x: -acca_val(*x))


def acca_try(fx, cap, keys, low, high, max_each):
    """Legs between low% and high%, one market at a time in turn; one per match."""
    lists = [sorted([r for r in fx if acca_val(r, k) is not None and low.get(k, 0) <= acca_val(r, k) <= high],
                    key=lambda r: -acca_val(r, k)) for k in keys]
    idx, used, per, legs, each = [0] * len(keys), set(), {}, [], 0
    while len(legs) < 8:
        added = False
        for i, k in enumerate(keys):
            if len(legs) >= 8 or (k == "each" and each >= max_each):
                continue
            while idx[i] < len(lists[i]):
                r = lists[i][idx[i]]
                idx[i] += 1
                if r["match_id"] in used or per.get(r["league"], 0) >= cap:
                    continue
                used.add(r["match_id"])
                per[r["league"]] = per.get(r["league"], 0) + 1
                legs.append((r, k))
                each += k == "each"
                added = True
                break
        if not added:
            break
    return sorted(legs, key=lambda x: -acca_val(*x))


def team_acca(fx, kind):
    """2 Up ("up") or team goals ("g2"): 8 teams, one per match, max 3 per league. 2 Up legs need match odds of 1/2
    or bigger that beat our chance of the bet paying out."""
    sides = []
    for r in fx:
        for s, side in enumerate(("h", "a")):
            p = r["%s_%s" % (kind, side)]
            if p is None:
                continue
            if kind == "up":
                price = r["win_%sp" % side]
                if not price or price < 1.5 or price * r["pay_" + side] <= 100:
                    continue
            sides.append((r, s, p))
    out, used, per = [], set(), {}
    for r, s, p in sorted(sides, key=lambda x: (-x[2], x[0]["kickoff"], x[0]["home"])):
        if len(out) < 8 and r["match_id"] not in used and per.get(r["league"], 0) < 3:
            used.add(r["match_id"])
            per[r["league"]] = per.get(r["league"], 0) + 1
            out.append((r, s, p))
    return out


def lead_acca(fx, value):
    """Same rules as the web page: 10 teams, one per match, max 4 per league; value = bookies' price 1/2 or bigger."""
    sides = []
    for r in fx:
        for s, side in enumerate(("h", "a")):
            p, price = r["lead_" + side], r["lead_%sp" % side]
            if p is None or (value and (price is None or price < 1.5)):
                continue
            sides.append((r, s, p))
    out, used, per = [], set(), {}
    for r, s, p in sorted(sides, key=lambda x: (-x[2], x[0]["kickoff"], x[0]["home"])):
        if r["match_id"] in used or per.get(r["league"], 0) >= 4:
            continue
        used.add(r["match_id"])
        per[r["league"]] = per.get(r["league"], 0) + 1
        out.append((r, s, p))
        if len(out) == 10:
            break
    return out


def history(con, today, days=31):
    """How each day's lists did over the last month."""
    from datetime import timedelta
    first = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM picks WHERE kickoff >= ? AND kickoff < ? ORDER BY kickoff", (first, today))]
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
        acca = [leg(r, k) for r, k in mixed_acca(fx, d)]
        if any(r["o15"] is not None for r in fx):  # days before the other markets existed have no acca
            lists.append({"id": "acca", "name": "%d-fold acca" % len(acca), "acca": True, "legs": acca})
        o15 = sorted([r for r in fx if r["o15"] is not None and (r["o15p"] >= 1.2 if r["o15p"] else r["o15"] <= 80)], key=lambda r: -r["o15"])[:15]
        lists.append({"id": "o15acca", "name": "Over 1.5 %d-fold (bonus-friendly)" % len(o15), "acca": True,
                      "legs": [leg(r, "o15") for r in o15]})
        for k, name in MARKETS[1:]:
            top = sorted([r for r in fx if r[k] is not None], key=lambda r: -r[k])[:10]
            lists.append({"id": k, "name": "%s top %d" % (name, len(top)), "legs": [leg(r, k) for r in top]})

        def lead_leg(r, s, p):
            won = r["led_away" if s else "led_home"]
            return {"home": r["home"], "away": r["away"], "league": r["league"], "kickoff": r["kickoff"][11:16], "m": "lead",
                    "team": r["away" if s else "home"], "p": p, "won": None if won is None else bool(won),
                    "score": None if r["ft_home"] is None else "%s-%s" % (r["ft_home"], r["ft_away"])}
        for lid, label, v in (("lead", "To take the lead", False), ("leadv", "To take the lead value", True)):
            legs = [lead_leg(*x) for x in lead_acca(fx, v)]
            lists.append({"id": lid, "name": "%s %d-fold" % (label, len(legs)), "acca": True, "legs": legs})

        def team_leg(r, s, p, kind):
            mine, other = (r["ft_away"], r["ft_home"]) if s else (r["ft_home"], r["ft_away"])
            won = None
            if mine is not None:
                went = r["up2_away" if s else "up2_home"]
                won = mine >= 2 if kind == "g2" else True if mine > other else None if went is None else bool(went)
            return {"home": r["home"], "away": r["away"], "league": r["league"], "kickoff": r["kickoff"][11:16], "m": kind,
                    "team": r["away" if s else "home"], "p": p, "won": won,
                    "score": None if r["ft_home"] is None else "%s-%s" % (r["ft_home"], r["ft_away"])}
        for lid, label, kind in (("up2", "2 Up value", "up"), ("tg2", "Team goals", "g2")):
            legs = [team_leg(*x, kind) for x in team_acca(fx, kind)]
            lists.append({"id": lid, "name": "%s %d-fold" % (label, len(legs)), "acca": True, "legs": legs})
        cor = sorted([r for r in fx if r["c10"] is not None], key=lambda r: -r["c10"])[:10]
        lists.append({"id": "c10", "name": "10+ corners top %d" % len(cor), "legs": [
            {"home": r["home"], "away": r["away"], "league": r["league"], "kickoff": r["kickoff"][11:16], "m": "c10",
             "p": r["c10"], "won": None if r["corners"] is None else r["corners"] >= 10,
             "score": None if r["corners"] is None else "%d corners" % r["corners"]} for r in cor]})
        lists = [l for l in lists if len(l["legs"]) >= (2 if l.get("acca") else 1)]
        out.append({"day": d, "lists": lists})
    return out


def soft_download(url):
    """Like download(), but returns None instead of stopping the whole update."""
    try:
        return download(url)
    except SystemExit:
        print("  (couldn't download %s, skipping)" % url)
        return None


FAILED = []


def steady_download(url):
    """Tries a few times, then carries on without the file: the database still has everything from last time."""
    import time
    for wait in ((0, 10, 30) if len(FAILED) < 3 else (0,)):  # if the whole site is down, don't wait on every file
        time.sleep(wait)
        try:
            return download(url)
        except SystemExit as e:
            print("  %s" % e)
    FAILED.append(url)
    print("  Carrying on with the results already saved.")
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
            edge = home_edge(sum(x[3] for x in use), sum(x[4] for x in use), n)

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
                lead = lead_info([th, ta], edge, odds_1x2(r), over25_odds(r))
                ex = team_info([th, ta], edge, odds_1x2(r), over25_odds(r))
                if con is not None:
                    save_pick(con, "X%s|%s|%s" % (code, ko[:10], h), country + " · " + name, ko, h, a,
                              market_chances(None, [round(th, 3), round(ta, 3)]), now, lead, None, ex, book_o15(over25_odds(r)))
                lg["fixtures"].append({"kickoff": ko, "home": h, "away": a, "ex": ex,
                                       "tg": [round(th, 3), round(ta, 3)], "ld": lead, "st": [pg(h), pg(a)],
                                       "games": [st.get(h, [0])[0], st.get(a, [0])[0]],
                                       "o25": over25_odds(r) or None})
            out.append(lg)
            print("%s %s: %d results used, %d upcoming fixtures" % (country, name, n, len(lg["fixtures"])))
        except Exception as e:  # never let one extra league break the site
            print("%s %s: skipped (%s)" % (country, name, e))
    return out


# ---------- cups, European competitions and internationals (ESPN's free scores feed, no key) ----------
ESPN = "https://site.api.espn.com/apis/site/v2/sports/soccer/"
CUPS = [  # (ESPN code, name, the button it sits under on the site)
    ("uefa.champions", "Champions League", "Europe"), ("uefa.europa", "Europa League", "Europe"),
    ("uefa.europa.conf", "Conference League", "Europe"),
    ("eng.fa", "FA Cup", "Cups"), ("eng.league_cup", "League Cup", "Cups"), ("eng.trophy", "EFL Trophy", "Cups"),
    ("sco.tennents", "Scottish Cup", "Cups"), ("sco.cis", "Scottish League Cup", "Cups"),
    ("esp.copa_del_rey", "Copa del Rey", "Cups"), ("ita.coppa_italia", "Coppa Italia", "Cups"),
    ("ger.dfb_pokal", "DFB-Pokal", "Cups"), ("fra.coupe_de_france", "Coupe de France", "Cups"),
    ("ned.cup", "KNVB Cup", "Cups"), ("por.taca.portugal", "Taca de Portugal", "Cups"),
    ("uefa.nations", "Nations League", "International"),
    ("fifa.worldq.uefa", "World Cup qualifiers (Europe)", "International"),
    ("uefa.euroq", "Euro qualifiers", "International"), ("fifa.friendly", "Friendlies", "International"),
    ("fifa.world", "World Cup", "International"), ("uefa.euro", "Euros", "International"),
    ("fifa.worldq.conmebol", "World Cup qualifiers (S. America)", "International"),
    ("conmebol.america", "Copa America", "International"), ("caf.nations", "Africa Cup of Nations", "International"),
    # extra leagues that only ESPN has (worked out the same way as the cup games)
    ("cze.1", "First League", "Czech Republic"), ("ned.2", "Eerste Divisie", "Netherlands"),
    ("aut.2", "2. Liga", "Austria"), ("sui.2", "Challenge League", "Switzerland"), ("den.2", "1st Division", "Denmark"),
    ("tur.2", "1. Lig", "Turkey"), ("isr.1", "Premier League", "Israel"), ("cyp.1", "First Division", "Cyprus"),
    ("nir.1", "Premiership", "Northern Ireland"), ("wal.1", "Cymru Premier", "Wales"),
    ("aus.1", "A-League", "Australia"),
]
REMOVED = ["Cksa.1", "XRUS"]  # Saudi Arabia, Russia
CUP_G = 1.35  # goals per team per game, used until a team has played plenty
CUP_K = 6


ESPN_DAYS = 8  # how far ahead to look on ESPN (keeps the number of requests down)


def espn(path):
    """ESPN's feed, politely: a short pause between requests and a few retries if it's busy."""
    import time
    for wait in (0, 3, 8, 20):
        if wait:
            time.sleep(wait)
        time.sleep(0.25)
        try:
            text = download(ESPN + path)
            if text is None:
                return None  # 404: nothing there
            return json.loads(text)
        except (SystemExit, ValueError):
            continue
    print("  (ESPN didn't answer: %s)" % path)
    return None


def uk_time(iso):
    """ESPN gives UTC times like 2026-12-17T17:45Z; the site shows UK time."""
    try:
        d = datetime.strptime(iso.replace("Z", "")[:16], "%Y-%m-%dT%H:%M")
    except (AttributeError, ValueError):
        return None
    try:
        from datetime import timezone
        from zoneinfo import ZoneInfo
        return d.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Europe/London")).replace(tzinfo=None)
    except Exception:
        return d


def espn_score(c):
    s = c.get("score")
    if isinstance(s, dict):
        s = s.get("value")
    return num(s)


def espn_sides(ev):
    comp = (ev.get("competitions") or [{}])[0]
    cs = comp.get("competitors") or []
    home = next((c for c in cs if c.get("homeAway") == "home"), None)
    away = next((c for c in cs if c.get("homeAway") == "away"), None)
    return comp, home, away


def espn_done(ev):
    for st in (ev.get("status"), ((ev.get("competitions") or [{}])[0]).get("status")):
        if ((st or {}).get("type") or {}).get("completed"):
            return True
    return False


def espn_result(ev):
    """90-minute score and half-time score worked out from the goal times. None if not finished."""
    if not espn_done(ev):
        return None
    comp, home, away = espn_sides(ev)
    if not home or not away:
        return None
    fh, fa = espn_score(home), espn_score(away)
    if fh is None or fa is None:
        return None
    goals = [d for d in comp.get("details") or [] if d.get("scoringPlay")]
    if not goals:
        return (0, 0, 0, 0) if fh == fa == 0 else (None, None, fh, fa)
    hid = (home.get("team") or {}).get("id")
    s = [0, 0, 0, 0]  # ht home, ht away, 90 home, 90 away
    for d in goals:
        clock = ((d.get("clock") or {}).get("displayValue") or "").strip()
        try:
            base = int(clock.split("'")[0])
        except ValueError:
            continue
        if base > 90 and "+" not in clock:  # extra time doesn't count for these markets
            continue
        side = 0 if (d.get("team") or {}).get("id") == hid else 1
        if base <= 45:
            s[side] += 1
        s[2 + side] += 1
    return tuple(s)


def espn_led(ev):
    """[home led, away led, home went 2 up, away went 2 up] in the 90 minutes, from the order of the goals
    (1/0 each, None where the score alone can't say). None if there's no result."""
    res = espn_result(ev)
    if not res:
        return None
    from_score = (*lead_from_score(res), *up2_from_score(res))
    if None in res or res[2] == res[3] == 0:
        return from_score
    comp, home, _ = espn_sides(ev)
    hid = (home.get("team") or {}).get("id")
    goals = []
    for d in comp.get("details") or []:
        if not d.get("scoringPlay"):
            continue
        t = [int(x) for x in re.findall(r"\d+", ((d.get("clock") or {}).get("displayValue") or ""))]
        if not t:
            return from_score
        if t[0] > 90 and len(t) == 1:
            continue
        goals.append((t[0], t[1] if len(t) > 1 else 0, (d.get("team") or {}).get("id") == hid))
    diff, best, worst = 0, 0, 0
    for _, _, is_home in sorted(goals, key=lambda g: g[:2]):
        diff += 1 if is_home else -1
        best, worst = max(best, diff), min(worst, diff)
    return int(best > 0), int(worst < 0), int(best > 1), int(worst < -1)


def save_led(con, mid, ev):
    led = espn_led(ev)
    if led:
        con.execute("UPDATE picks SET led_home=?, led_away=?, up2_home=?, up2_away=? WHERE match_id=?", (*led, mid))


def espn_1x2(ev):
    """Home/draw/away prices from ESPN's odds (DraftKings), as decimal odds."""
    comp = (ev.get("competitions") or [{}])[0]
    for o in comp.get("odds") or []:
        if not isinstance(o, dict):
            continue
        ml, out = o.get("moneyline") if isinstance(o.get("moneyline"), dict) else {}, []
        for side, old in (("home", "homeTeamOdds"), ("draw", "drawOdds"), ("away", "awayTeamOdds")):
            v, x = None, ml.get(side)
            if isinstance(x, dict):
                for k in ("close", "current", "open"):
                    if isinstance(x.get(k), dict):
                        v = v or american_to_decimal(x[k].get("odds"))
            y = o.get(old)
            out.append(v or (american_to_decimal(y.get("moneyLine")) if isinstance(y, dict) else None))
        if all(out):
            return out
    return None


def team_form(tid, national, cache, seasons):
    """Goals scored and conceded per game in the team's recent proper games (all competitions)."""
    if tid in cache:
        return cache[tid]
    events, seen = [], set()
    for yr in seasons:
        for ev in (espn("all/teams/%s/schedule?season=%s" % (tid, yr)) or {}).get("events") or []:
            if ev.get("id") not in seen:
                seen.add(ev.get("id"))
                events.append(ev)
    games = []
    for ev in events:
        slug = ((ev.get("league") or {}).get("slug") or "")
        if "friendly" in slug and not national:
            continue
        if not espn_done(ev):
            continue
        _, h, a = espn_sides(ev)
        if not h or not a:
            continue
        gh, ga = espn_score(h), espn_score(a)
        if gh is None or ga is None:
            continue
        mine, other = (gh, ga) if (h.get("team") or {}).get("id") == tid else (ga, gh)
        games.append((ev.get("date") or "", mine, other))
    games = sorted(games, reverse=True)[:20]
    n = len(games)
    out = [n, sum(g[1] for g in games), sum(g[2] for g in games)]
    cache[tid] = out
    return out


def cup_rate(f, col):
    g = f[0]
    per = f[col] / g if g else CUP_G
    return (g * per + CUP_K * CUP_G) / (g + CUP_K)


def cups(today, until, days, con, now, share1, season):
    """Upcoming cup, European and international games, with results for the last few days."""
    from datetime import timedelta
    out, cache = [], {}  # team form is looked up once per team
    print("Downloading cups, European and international games...")
    for slug, name, group in CUPS:
        try:
            national = group == "International"
            fixtures, o25s, o12s, neutral = {}, {}, {}, set()
            for off in range(-3, min(days, ESPN_DAYS) + 1):
                day = (now + timedelta(days=off)).strftime("%Y%m%d")
                j = espn("%s/scoreboard?dates=%s" % (slug, day)) or {}
                for ev in j.get("events") or []:
                    if not isinstance(ev, dict):
                        continue
                    when = uk_time(ev.get("date"))
                    _, h, a = espn_sides(ev)
                    if not when or not h or not a:
                        continue
                    hn, an = (h.get("team") or {}).get("displayName"), (a.get("team") or {}).get("displayName")
                    if not hn or not an:
                        continue
                    ko = when.strftime("%Y-%m-%dT%H:%M")
                    mid = "C%s|%s|%s" % (slug, ko[:10], hn)
                    res = espn_result(ev)
                    if res:
                        con.execute("UPDATE picks SET ht_home=?, ht_away=?, ft_home=?, ft_away=? WHERE match_id=?",
                                    (*res, mid))
                        save_led(con, mid, ev)
                        continue
                    if off < 0 or ko[:10] < today or when.timestamp() > until:
                        continue
                    o = espn_over25(ev)
                    if o:
                        o25s[mid] = {"dk": o}
                    o12s[mid] = espn_1x2(ev)
                    if ((ev.get("competitions") or [{}])[0]).get("neutralSite"):
                        neutral.add(mid)
                    fixtures[mid] = (ko, hn, an, (h.get("team") or {}).get("id"), (a.get("team") or {}).get("id"))
            lg = {"id": "C" + slug, "name": name, "country": group, "played": 0,
                  "avg": [round(2 * CUP_G * share1, 2), round(2 * CUP_G * (1 - share1), 2)], "fixtures": []}
            for mid, (ko, hn, an, hid, aid) in sorted(fixtures.items(), key=lambda x: x[1][0]):
                yrs = [now.year, now.year - 1] if national else [season]
                fh, fa = team_form(hid, national, cache, yrs), team_form(aid, national, cache, yrs)
                th = cup_rate(fh, 1) * cup_rate(fa, 2) / CUP_G
                ta = cup_rate(fa, 1) * cup_rate(fh, 2) / CUP_G
                tot = th + ta
                xg = [round(tot * share1, 2), round(tot * (1 - share1), 2)]
                p = [round((1 - math.exp(-x)) * 100) for x in xg]

                def st(f):
                    if not f[0]:
                        return [0, None, None, None, None]
                    s_, c_ = f[1] / f[0], f[2] / f[0]
                    return [f[0], round(s_ * share1, 2), round(c_ * share1, 2),
                            round(s_ * (1 - share1), 2), round(c_ * (1 - share1), 2)]
                # these stats don't know how strong each team's opponents were, so lean more on the bookies
                lead = lead_info([th, ta], 1.0 if mid in neutral else 1.12, o12s.get(mid), o25s.get(mid), 0.7)
                ex = team_info([th, ta], 1.0 if mid in neutral else 1.12, o12s.get(mid), o25s.get(mid), 0.7)
                save_pick(con, mid, group + " · " + name, ko, hn, an,
                          market_chances(xg, [round(th, 3), round(ta, 3)]), now, lead, None, ex, book_o15(o25s.get(mid)))
                lg["fixtures"].append({"kickoff": ko, "home": hn, "away": an, "ex": ex, "xg": xg, "p": p,
                                       "tg": [round(th, 3), round(ta, 3)], "ld": lead, "st": [st(fh), st(fa)],
                                       "o25": o25s.get(mid), "games": [fh[0], fa[0]], "est": True})
            if lg["fixtures"]:
                out.append(lg)
            print("%s %s: %d upcoming games" % (group, name, len(lg["fixtures"])))
        except Exception as e:  # never let one competition break the site
            print("%s %s: skipped (%s)" % (group, name, e))
    return out


# ---------- league fixtures from ESPN too, so the weekend shows up early ----------
ESPN_LEAGUES = {"E0": "eng.1", "E1": "eng.2", "E2": "eng.3", "E3": "eng.4", "EC": "eng.5", "SC0": "sco.1", "SC1": "sco.2",
                "SC2": "sco.3", "SC3": "sco.4", "D1": "ger.1", "D2": "ger.2", "SP1": "esp.1", "SP2": "esp.2", "I1": "ita.1",
                "I2": "ita.2", "F1": "fra.1", "F2": "fra.2", "N1": "ned.1", "B1": "bel.1", "P1": "por.1", "T1": "tur.1",
                "G1": "gre.1"}
STOP = {"fc", "afc", "cf", "sc", "the", "ksv", "kv", "kvc", "rc", "cd", "us", "ss", "ac", "tsv", "vfl", "vfb", "sv", "spvgg",
        "ssc", "sk", "fk", "bk", "if", "aif", "k", "1", "04", "07", "98", "96", "05", "1846", "1899", "de", "nfc", "raal"}
SWAP = {"utd": "united", "rvs": "rovers", "weds": "wednesday", "nottm": "nottingham", "nott": "nottingham", "man": "manchester",
        "ath": "athletic", "sp": "sporting", "st": "saint", "ein": "eintracht", "peterboro": "peterborough", "koln": "cologne",
        "mgladbach": "monchengladbach", "espanol": "espanyol", "olympiakos": "olympiacos", "levadeiakos": "levadiakos",
        "goztep": "goztepe", "buyuksehyr": "basaksehir", "sth": "south", "for": "fortuna", "psg": "paris saint germain"}
ALIAS = {  # football-data name -> words that ESPN uses
    "Tottenham": "tottenham hotspur", "Ath Madrid": "atletico madrid", "Ath Bilbao": "athletic club", "La Coruna": "deportivo",
    "Santander": "racing santander", "Vallecano": "rayo vallecano", "Celta B": "celta fortuna", "Sociedad B": "real sociedad ii",
    "Sociedad": "real sociedad", "Inter": "internazionale", "Sp Lisbon": "sporting cp", "Sp Braga": "braga",
    "Guimaraes": "vitoria guimaraes", "Paris SG": "paris saint germain", "Inverness C": "inverness caledonian thistle",
    "Queens Park": "queens park", "St. Gilloise": "union gilloise", "St Truiden": "sint truidense", "Waregem": "zulte waregem",
    "Beveren": "waasland beveren", "Standard": "standard liege", "Den Haag": "ado den haag", "Nijmegen": "nec nijmegen",
    "Erzurumspor": "erzurum bb", "Rizespor": "caykur rizespor", "AEK": "aek athens", "Betis": "real betis", "Celta": "celta vigo",
    "Hearts": "heart of midlothian", "Bayern Munich": "bayern munich", "Wolves": "wolverhampton wanderers", "Karlsruhe": "karlsruher",
}


def team_norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("'", "")
    words = [SWAP.get(w, w) for w in re.split(r"[^a-z0-9]+", s) if w]
    return " ".join(w for w in words if w not in STOP)


def match_teams(fd_names, espn_teams):
    """espn_teams: list of (display, short). Returns {espn display name: football-data name}."""
    def score(fd, et):
        a = team_norm(ALIAS.get(fd, fd))
        best = 0
        for e in et:
            b = team_norm(e)
            if not a or not b:
                continue
            if a == b:
                return 1.0
            r = difflib.SequenceMatcher(None, a, b).ratio()
            aw, bw = set(a.split()), set(b.split())
            if aw <= bw or bw <= aw:
                r = max(r, 0.85)
            best = max(best, r)
        return best
    pairs = sorted(((score(fd, et), fd, et[0]) for fd in fd_names for et in espn_teams), reverse=True)
    out, used = {}, set()
    for sc, fd, ed in pairs:
        if sc < 0.6:
            break
        if ed in out or fd in used:
            continue
        out[ed] = fd
        used.add(fd)
    return out


def american_to_decimal(v):
    try:
        v = float(str(v).replace("+", ""))
    except (TypeError, ValueError):
        return None
    if v >= 100:
        return round(1 + v / 100, 2)
    if v <= -100:
        return round(1 + 100 / -v, 2)
    return None


def espn_over25(ev):
    """Over 2.5 goals price from ESPN's odds (DraftKings), as decimal odds."""
    comp = (ev.get("competitions") or [{}])[0]
    for o in comp.get("odds") or []:
        if not isinstance(o, dict):  # ESPN sometimes sends an empty slot
            continue
        over = (((o.get("total") or {}).get("over")) or {})
        if not isinstance(over, dict):
            continue
        for k in ("close", "current", "open"):
            x = over.get(k) or {}
            if not isinstance(x, dict):
                continue
            if str(x.get("line", "")).lower().replace(" ", "") in ("o2.5", "2.5"):
                d = american_to_decimal(x.get("odds"))
                if d and d > 1:
                    return d
    return None


def espn_league_fixtures(con, season, days, now):
    """Adds upcoming league games from ESPN (matched to football-data's team names). Returns over 2.5 and match odds by match id."""
    from datetime import timedelta
    odds, o12s, added = {}, {}, 0
    print("Downloading league fixtures from ESPN...")
    for code, slug in ESPN_LEAGUES.items():
        try:
            fd = sorted({t for r in con.execute("SELECT home, away FROM matches WHERE league=? AND season=?",
                                                (code, season)) for t in r})
            if not fd:
                continue
            evs = []
            for off in range(-3, min(days, ESPN_DAYS) + 1):  # last 3 days too, for quick results
                j = espn("%s/scoreboard?dates=%s" % (slug, (now + timedelta(days=off)).strftime("%Y%m%d"))) or {}
                evs += j.get("events") or []
            teams = {}
            for ev in evs:
                for c in espn_sides(ev)[1:]:
                    t = (c or {}).get("team") or {}
                    if t.get("displayName"):
                        teams[t["displayName"]] = (t["displayName"], t.get("shortDisplayName") or "")
            names = match_teams(fd, list(teams.values()))
            n = 0
            for ev in evs:
                if espn_done(ev):
                    # finished: fill in the result for our saved pick now, instead of waiting
                    # days for football-data (which replaces it later when it catches up)
                    res, when = espn_result(ev), uk_time(ev.get("date"))
                    hn = names.get(((espn_sides(ev)[1] or {}).get("team") or {}).get("displayName"))
                    if res and when and hn:
                        mid = "%s|%s|%s" % (code, when.strftime("%Y-%m-%d"), hn)
                        con.execute("UPDATE picks SET ht_home=?, ht_away=?, ft_home=?, ft_away=? WHERE match_id=?", (*res, mid))
                        save_led(con, mid, ev)
                    continue
                when = uk_time(ev.get("date"))
                _, h, a = espn_sides(ev)
                if not when or not h or not a:
                    continue
                hn = names.get((h.get("team") or {}).get("displayName"))
                an = names.get((a.get("team") or {}).get("displayName"))
                if not hn or not an:
                    continue
                ko = when.strftime("%Y-%m-%dT%H:%M")
                mid = "%s|%s|%s" % (code, ko[:10], hn)
                con.execute("INSERT OR IGNORE INTO matches VALUES (?,?,?,?,?,?,NULL,NULL,NULL,NULL)",
                            (mid, code, season, ko, hn, an))
                o = espn_over25(ev)
                if o:
                    odds[mid] = {"dk": o}
                o = espn_1x2(ev)
                if o:
                    o12s[mid] = o
                n += 1
            added += n
        except Exception as e:  # never let one league break the site
            print("  %s: ESPN fixtures skipped (%s)" % (code, e))
    print("  %d league fixtures from ESPN" % added)
    return odds, o12s


def main():
    season, days = load_settings()
    code_season = "%02d%02d" % (season % 100, (season + 1) % 100)  # 2026 -> 2627
    con = db()
    corners = {}

    for code, name, country in LEAGUES:
        con.execute("INSERT OR REPLACE INTO leagues VALUES (?,?)", (code, name))
        print("Downloading %s %s results..." % (country, name))
        res = rows(steady_download("%s/mmz4281/%s/%s.csv" % (BASE, code_season, code)))
        for r in res:
            save_match(con, code, season, r, played=True)
        print("  %d results" % len(res))
        if code in CORNER_LEAGUES:
            corners[code] = corner_stats(res)
            for r in res:
                hc, ac, mid = num(r.get("HC")), num(r.get("AC")), fixture_id(code, r)
                if mid and hc is not None and ac is not None:
                    con.execute("UPDATE picks SET corners=? WHERE match_id=?", (hc + ac, mid))

    print("Downloading upcoming fixtures...")
    fx = rows(steady_download(BASE + "/fixtures.csv"))
    codes = {c for c, _, _ in LEAGUES}
    mine = []
    odds, o12s = {}, {}
    for r in fx:
        div = (r.get("Div") or r.get("﻿Div") or "").strip()
        if div in codes:
            mine.append(r)
            save_match(con, div, season, r, played=False)
            o = over25_odds(r)
            fid = fixture_id(div, r)
            if o and fid:
                odds[fid] = o
            o = odds_1x2(r)
            if o and fid:
                o12s[fid] = o
    print("  %d fixtures in your leagues" % len(mine))
    try:
        more25, more12 = espn_league_fixtures(con, season, days, datetime.now())
        for mid, o in more25.items():
            odds.setdefault(mid, o)
        for mid, o in more12.items():
            o12s.setdefault(mid, o)
    except Exception as e:
        print("ESPN league fixtures skipped (%s)" % e)
    con.commit()

    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    for gone in REMOVED:  # leagues taken off the site: forget their upcoming picks
        con.execute("DELETE FROM picks WHERE match_id LIKE ? AND kickoff >= ?", (gone + "|%", today))
    until = now.timestamp() + days * 86400
    site = {"updated": now.strftime("%a %d %b %Y, %H:%M"), "season": season, "leagues": []}
    for code, name, country in LEAGUES:
        s, avg, played = team_stats(con, code, season)
        fix = half_fix(con, code, season, avg)
        gh, ga = con.execute("""SELECT COALESCE(SUM(ft_home), 0), COALESCE(SUM(ft_away), 0) FROM matches
                                WHERE league=? AND season=? AND ft_home IS NOT NULL""", (code, season)).fetchone()
        edge = home_edge(gh, ga, played)
        lg = {"id": code, "name": name, "country": country, "played": played,
              "avg": [round(avg[0] * 2, 2), round(avg[1] * 2, 2)], "fixtures": []}
        for mid, ko, h, a in con.execute(
                """SELECT id, kickoff, home, away FROM matches
                   WHERE league=? AND season=? AND ft_home IS NULL AND kickoff>=?
                   ORDER BY kickoff""", (code, season, today)).fetchall():
            if datetime.strptime(ko, "%Y-%m-%dT%H:%M").timestamp() > until:
                continue
            e, tg = expected(s, avg, h, a)
            e = [max(0.05, x + fix[i]) for i, x in enumerate(e)]
            p = [round((1 - math.exp(-x)) * 100) for x in e]
            con.execute("INSERT OR REPLACE INTO predictions VALUES (?,?,?,?,?,?)",
                        (mid, e[0], e[1], p[0], p[1], now.isoformat()))
            lead = lead_info(tg, edge, o12s.get(mid), odds.get(mid))
            ex = team_info(tg, edge, o12s.get(mid), odds.get(mid))
            cor = corner_chance(corners.get(code), h, a)
            save_pick(con, mid, country + " · " + name, ko, h, a,
                      market_chances([round(e[0], 2), round(e[1], 2)], [round(tg[0], 3), round(tg[1], 3)]), now,
                      lead, cor[0] if cor else None, ex, book_o15(odds.get(mid)))
            lg["fixtures"].append({"kickoff": ko, "home": h, "away": a, "ex": ex,
                                   "xg": [round(e[0], 2), round(e[1], 2)], "p": p,
                                   "tg": [round(tg[0], 3), round(tg[1], 3)], "ld": lead, "cor": cor,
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
                   WHERE match_id NOT LIKE 'X%' AND match_id NOT LIKE 'C%'
                   AND EXISTS (SELECT 1 FROM matches m WHERE m.id=picks.match_id AND m.ft_home IS NOT NULL)""")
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
        h1 = sum(l["avg"][0] * l["played"] for l in site["leagues"] if not l.get("ftonly") and l["played"])
        h2 = sum(l["avg"][1] * l["played"] for l in site["leagues"] if not l.get("ftonly") and l["played"])
        share1 = h1 / (h1 + h2) if h1 + h2 else 0.44  # share of goals that come in the first half
        site["leagues"] += cups(today, until, days, con, now, share1, season)
        con.commit()
    except Exception as e:
        print("Cups skipped (%s)" % e)
    # where we never saw the order of the goals, the half-time and full-time scores often settle who led
    for mid, *sc in con.execute("""SELECT match_id, ht_home, ht_away, ft_home, ft_away FROM picks
                                   WHERE led_home IS NULL AND ft_home IS NOT NULL""").fetchall():
        con.execute("UPDATE picks SET led_home=?, led_away=? WHERE match_id=?", (*lead_from_score(sc), mid))
    for mid, *sc in con.execute("""SELECT match_id, ht_home, ht_away, ft_home, ft_away FROM picks
                                   WHERE up2_home IS NULL AND up_h IS NOT NULL AND ft_home IS NOT NULL""").fetchall():
        con.execute("UPDATE picks SET up2_home=?, up2_away=? WHERE match_id=?", (*up2_from_score(sc), mid))
    con.commit()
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

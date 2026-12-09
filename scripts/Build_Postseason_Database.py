"""
Build_Postseason_Database.py
============================

Builds the data file behind the "Postseason Database" page.

Output: output/postseason/postseason_database.json

What it contains
----------------
1. Placements (all-time, all 9 sports)
   Every state champion, runner-up, 3rd, 4th and other Final Four team
   from output/state_tournament_history.json (some sports go back to 1926),
   plus anything you add by hand in data/postseason_additions.json.

2. Games (2010+ football, 2012+ for the other fall/winter sports)
   Quarterfinal, semifinal, 3rd place and state title games, rebuilt by
   matching the Final Four teams above against each season's schedule:
     - Title game   = champion's last game (must be vs the runner-up)
     - 3rd place    = 3rd place team's last game (must be vs the 4th place team)
     - Semifinal    = the game before a team's last game, vs another Final Four team
                      (for teams that lost a semi with no 3rd place game played,
                      it is their last game)
     - Quarterfinal = the game right before each Final Four team's semifinal
   Any game that does not pass those checks is left out and listed in
   output/postseason/postseason_build_report.json so you can fix the source data.

3. Ratings context
   Each team's end-of-season OVR rating, statewide OVR rank and class OVR
   rank for that season. Note these are FINAL ratings (they include the
   postseason), not pre-game ratings.

4. Program round stats (all-time) from state_tournament_history.json.

Sources
-------
  output/state_tournament_history.json
  output/{sport}_schedule_{year}.json                 (football, boys soccer,
                                                       volleyball, fall softball)
  output/boys_basketball_schedule_{y}-{y+1}.json      (boys basketball)
  Girls_Basketball_Ratings_{y}-{y+1}/girls_basketball_scoreboard_{y}.csv
  Girls_Basketball_Ratings_{y}-{y+1}/girls_basketball_ratings_{y}.json
                                                      (girls basketball, from GitHub)
  output/mshsaa_historical_records/{sport}/*_Ratings_History_*.json
  output/schools.json, school_aliases.json, Aliases.json (name -> slug)

Baseball, Spring Softball and Girls Soccer get placements only until their
historical schedules are backfilled. Add them to GAME_SPORTS when ready.

Run from the repo root:
    python scripts/Build_Postseason_Database.py
"""

import csv
import glob
import io
import json
import os
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

HISTORY_PATH = "output/state_tournament_history.json"
ADDITIONS_PATH = "data/postseason_additions.json"
OUT_DIR = "output/postseason"
OUT_PATH = os.path.join(OUT_DIR, "postseason_database.json")
REPORT_PATH = os.path.join(OUT_DIR, "postseason_build_report.json")
RAW = "https://raw.githubusercontent.com/AllMOSports"

# season 'type' decides how labels display:
#   fall   "2025-2026" -> "2025"     winter "2025-2026" -> "2025-26"     spring "2026" -> "2026"
SPORTS = {
    "football":         {"label": "Football",         "gender": "boys",  "season": "fall"},
    "boys_soccer":      {"label": "Boys Soccer",      "gender": "boys",  "season": "fall"},
    "girls_volleyball": {"label": "Girls Volleyball", "gender": "girls", "season": "fall"},
    "fall_softball":    {"label": "Fall Softball",    "gender": "girls", "season": "fall"},
    "boys_basketball":  {"label": "Boys Basketball",  "gender": "boys",  "season": "winter"},
    "girls_basketball": {"label": "Girls Basketball", "gender": "girls", "season": "winter"},
    "baseball":         {"label": "Baseball",         "gender": "boys",  "season": "spring"},
    "girls_soccer":     {"label": "Girls Soccer",     "gender": "girls", "season": "spring"},
    "spring_softball":  {"label": "Spring Softball",  "gender": "girls", "season": "spring"},
}

# Sports with game-level data, and the first season with schedules.
GAME_SPORTS = {
    "football": 2010,
    "boys_soccer": 2012,
    "girls_volleyball": 2012,
    "fall_softball": 2012,
    "boys_basketball": 2012,
    "girls_basketball": 2012,
}

RATINGS_HISTORY = {
    "football": "output/mshsaa_historical_records/football/Football_Ratings_History_*.json",
    "boys_basketball": "output/mshsaa_historical_records/boys_basketball/Boys_Basketball_Ratings_History_*.json",
    "boys_soccer": "output/mshsaa_historical_records/boys_soccer/Boys_Soccer_Ratings_History_*.json",
    "girls_volleyball": "output/mshsaa_historical_records/girls_volleyball/Girls_Volleyball_Ratings_History_*.json",
    "fall_softball": "output/mshsaa_historical_records/fall_softball/Fall_Softball_Ratings_History_*.json",
}

PLACE_KEYS = [
    ("state_championships", 1),
    ("runner_up_finishes", 2),
    ("third_place_finishes", 3),
    ("fourth_place_finishes", 4),
]
FF_KEY = "final_four_appearances"     # anything left here becomes place 5 ("Final Four")

ROUNDS = {"QF": "Quarterfinal", "SF": "Semifinal", "3P": "3rd Place", "F": "State Title"}


# --------------------------------------------------------------- helpers --
def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.read().decode("utf-8")
    except Exception as e:
        print(f"  skip {url}: {e}")
        return None


# History-file spellings that don't match schools.json or the schedules.
EXTRA_ALIASES = {
    "DeSmet": "De Smet Jesuit",
    "St. Mary's St. Louis": "St. Mary's South Side",
    "Father Tolton Regional Catholic": "Father Tolton",
    "Jefferson Conception": "Jefferson (Conception)",
    "Northeast Cairo": "Northeast (Cairo)",
    "Southwest Livingston County": "Southwest (Livingston County)",
    "New Heights Christian Academy": "New Heights Christian",
    "Hogan Prep": "Hogan Prep Academy Charter",
    "DeLaSalle Charter KC": "DeLaSalle Charter (KC)",
    "Thomas Jefferson Independent": "Thomas Jefferson Independent Day",
}


def norm(name):
    s = (name or "").lower().replace("&", " and ").replace("saint ", "st. ")
    s = re.sub(r"[^a-z0-9() ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


class Names:
    """Resolves any school name spelling to one key (the slug when known)."""

    def __init__(self):
        self.slug = {}          # norm(name) -> slug
        self.display = {}       # slug -> display name
        aliases = load_json("school_aliases.json", {}) or {}
        for k, v in aliases.items():
            self.slug[norm(k)] = v
        schools = (load_json("output/schools.json", {}) or {}).get("schools", {})
        for s, v in schools.items():
            for k in ("mshsaa_name", "name"):
                if v.get(k):
                    self.slug.setdefault(norm(v[k]), s)
            self.display[s] = v.get("name") or v.get("mshsaa_name") or s
        # Aliases.json maps a lower-case alias to a canonical name
        for k, v in (load_json("Aliases.json", {}) or {}).items():
            if norm(v) in self.slug:
                self.slug.setdefault(norm(k), self.slug[norm(v)])
        self.logos = set()
        if os.path.isdir("logos_main2"):
            self.logos = {f[:-4] for f in os.listdir("logos_main2") if f.endswith(".png")}

    def key(self, name):
        name = EXTRA_ALIASES.get(name, name)
        n = norm(name)
        if n in self.slug:
            return self.slug[n]
        # Co-ops ("Jefferson (Conception) with South Nodaway") -> host school
        host = re.split(r"\s+with\s+|/", name)[0].strip()
        host = EXTRA_ALIASES.get(host, host)
        if norm(host) in self.slug:
            return self.slug[norm(host)]
        return "~" + norm(host)

    def slug_of(self, name):
        k = self.key(name)
        return None if k.startswith("~") else k


def start_year(label):
    return int(str(label)[:4])


def school_year(sport, label):
    """Season label -> school year it belongs to, e.g. '2025-26'."""
    y = start_year(label)
    if SPORTS[sport]["season"] == "spring":
        y -= 1
    return f"{y}-{str(y + 1)[2:]}"


def display_season(sport, label):
    y = start_year(label)
    t = SPORTS[sport]["season"]
    if t == "fall":
        return str(y)
    if t == "winter":
        return f"{y}-{str(y + 1)[2:]}"
    return str(label)[:4]


def class_label(c):
    c = str(c).strip()
    return f"Class {c}" if re.fullmatch(r"\d", c) else c


# ------------------------------------------------------------ placements --
def build_placements(names, report):
    hist = load_json(HISTORY_PATH)
    if not hist:
        sys.exit(f"Missing {HISTORY_PATH}")
    rows = {}
    round_stats = defaultdict(dict)
    for team, sports in hist["teams"].items():
        for sport, s in sports.items():
            if sport not in SPORTS:
                continue
            seen = set()
            for key, place in PLACE_KEYS:
                for y in s.get(key, {}).get("years", []):
                    k = (sport, y["year"], class_label(y["class"]), team)
                    if k in seen:
                        continue
                    seen.add(k)
                    rows[k] = place
            for y in s.get(FF_KEY, {}).get("years", []):
                k = (sport, y["year"], class_label(y["class"]), team)
                if k not in seen:
                    rows[k] = 5
            rs = s.get("round_stats") or {}
            compact = {r: [v.get("w", 0), v.get("l", 0)] for r, v in rs.items() if v.get("gp")}
            if compact:
                round_stats[names.key(team)][sport] = compact

    # Hand-entered additions (e.g. a season finished after the history file was built)
    adds = load_json(ADDITIONS_PATH, {}) or {}
    for a in adds.get("placements", []):
        if a.get("sport") not in SPORTS:
            report["additions_skipped"].append(a)
            continue
        rows[(a["sport"], str(a["season"]), class_label(a["class"]), a["team"])] = int(a["place"])

    out = []
    for (sport, label, cls, team), place in rows.items():
        out.append({
            "sport": sport, "season": label, "class": cls, "team": team,
            "key": names.key(team), "place": place,
        })
    out.sort(key=lambda r: (r["sport"], r["season"], r["class"], r["place"], r["team"]))
    return out, round_stats


# ------------------------------------------------------------- schedules --
def schedule_from_output(sport, year):
    if sport == "boys_basketball":
        path = f"output/boys_basketball_schedule_{year}-{year + 1}.json"
    else:
        path = f"output/{sport}_schedule_{year}.json"
    d = load_json(path)
    return d.get("teams") if d else None


def schedule_from_scoreboard_csv(text):
    """Home/Away scoreboard CSV -> {team: [game, ...]} like the schedule files."""
    teams = defaultdict(list)
    for r in csv.DictReader(io.StringIO(text)):
        try:
            hs, as_ = int(r["Home Score"]), int(r["Away Score"])
        except (ValueError, KeyError, TypeError):
            continue
        h, a, d = r["Home Team"], r["Away Team"], r["Date"]
        teams[h].append({"date": d, "opponent": a, "team_score": hs, "opp_score": as_,
                         "result": "W" if hs > as_ else ("L" if hs < as_ else "T")})
        teams[a].append({"date": d, "opponent": h, "team_score": as_, "opp_score": hs,
                         "result": "W" if as_ > hs else ("L" if as_ < hs else "T")})
    return teams


def load_schedule(sport, year):
    if sport == "girls_basketball":
        text = fetch(f"{RAW}/Girls_Basketball_Ratings_{year}-{year + 1}/main/girls_basketball_scoreboard_{year}.csv")
        return schedule_from_scoreboard_csv(text) if text else None
    return schedule_from_output(sport, year)


def index_schedule(teams, names):
    """key -> sorted, de-duplicated list of (date, opp_key, opp_name, us, them)."""
    idx = {}
    for team, games in (teams or {}).items():
        if "'>" in team:            # scraper junk rows
            continue
        out, seen = [], set()
        for g in games:
            if g.get("team_score") is None or g.get("opp_score") is None:
                continue
            ok = names.key(g["opponent"])
            sig = (g["date"], ok)
            if sig in seen:
                continue
            seen.add(sig)
            out.append((g["date"], ok, g["opponent"], g["team_score"], g["opp_score"]))
        out.sort()
        k = names.key(team)
        if k in idx and len(idx[k]) >= len(out):
            continue
        idx[k] = out
    return idx


# --------------------------------------------------------------- ratings --
def load_ratings(sport, names):
    """year -> key -> {ovr, rank, crank, cls}."""
    seasons = {}
    if sport in RATINGS_HISTORY:
        files = sorted(glob.glob(RATINGS_HISTORY[sport]))
        if files:
            d = load_json(files[-1])
            for s in d.get("seasons", []):
                seasons[int(s["year"])] = s.get("teams", [])
    elif sport == "girls_basketball":
        for y in range(GAME_SPORTS[sport], datetime.now().year + 1):
            text = fetch(f"{RAW}/Girls_Basketball_Ratings_{y}-{y + 1}/main/girls_basketball_ratings_{y}.json")
            if text:
                try:
                    seasons[y] = json.loads(text).get("teams", [])
                except ValueError:
                    pass
    out = {}
    for y, teams in seasons.items():
        rated = [t for t in teams if t.get("ovr_rating") is not None]
        rated.sort(key=lambda t: -t["ovr_rating"])
        by_class = defaultdict(int)
        m = {}
        for i, t in enumerate(rated, 1):
            c = t.get("classification")
            by_class[c] += 1
            m[names.key(t["school"])] = {
                "ovr": round(t["ovr_rating"], 2), "rank": i,
                "crank": by_class[c] if c else None, "cls": c,
            }
        out[y] = m
    return out


# ---------------------------------------------------------- reconstruction --
MAX_GAP = 14     # days: a state-round game must fall this close to the next round


def days(a, b):
    return abs((datetime.strptime(a, "%Y-%m-%d") - datetime.strptime(b, "%Y-%m-%d")).days)

def find_games(sport, year, label, cls, group, sched, report):
    """group: {key: (team_name, place)} for one class/season's Final Four."""
    games = []
    issues = []
    used = set()     # (date, team, opp) already recorded

    def wins_vs(k, opps, before=None, near=None):
        """k's wins over anyone in opps (on or before a date, and within
        MAX_GAP days of `near` when given), latest last."""
        return [g for g in (sched.get(k) or [])
                if g[1] in opps and g[3] > g[4] and (before is None or g[0] <= before)
                and (near is None or days(g[0], near) <= MAX_GAP)
                and (g[0], k, g[1]) not in used]

    def add(rnd, k, g):
        date, ok, oname, us, them = g
        used.add((date, k, ok))
        used.add((date, ok, k))
        games.append({"round": rnd, "date": date, "a": k, "b": ok, "b_name": oname,
                      "sa": us, "sb": them})

    by_place = defaultdict(list)
    for k, (name, place) in group.items():
        by_place[place].append(k)
    champ = by_place[1][0] if by_place[1] else None
    ru = by_place[2][0] if by_place[2] else None
    third = by_place[3][0] if by_place[3] else None
    fourth = by_place[4][0] if by_place[4] else None
    members = set(group)
    ends = [sched[k][-1][0] for k in members if sched.get(k)]
    season_end = max(ends) if ends else None

    semi_date = {}   # team key -> date of its semifinal

    # Title game: the champion's latest win over the runner-up
    final_date = None
    if champ and ru:
        w = wins_vs(champ, {ru}, near=season_end)
        if w:
            add("F", champ, w[-1])
            final_date = w[-1][0]
        else:
            issues.append("no title game found (champion's win over the runner-up)")

    # 3rd place game: the 3rd place team's latest win over the 4th place team
    third_date = None
    if third and fourth:
        w = wins_vs(third, {fourth}, near=final_date or season_end)
        if w:
            add("3P", third, w[-1])
            third_date = w[-1][0]
        else:
            issues.append("no 3rd place game found (3rd place team's win over the 4th place team)")

    # Semifinals: champion and runner-up each beat one of the other Final Four teams
    losers = members - {champ, ru}
    for k, cap in ((champ, final_date), (ru, final_date)):
        if not k:
            continue
        w = wins_vs(k, losers, before=cap, near=cap or season_end)
        if w:
            g = w[-1]
            add("SF", k, g)
            semi_date[k] = g[0]
            semi_date[g[1]] = g[0]
        else:
            issues.append(f"no semifinal win found for {group[k][0]}")

    # Years with no title game (e.g. COVID Final Fours): pair the rest by their wins
    if not (champ and ru):
        for k in sorted(members):
            if k in semi_date:
                continue
            w = wins_vs(k, members - {k}, near=season_end)
            if w:
                g = w[-1]
                if g[1] not in semi_date:
                    add("SF", k, g)
                    semi_date[k] = semi_date[g[1]] = g[0]

    # Quarterfinals: each Final Four team's last win before its semifinal
    for k in members:
        d = semi_date.get(k)
        if not d:
            continue
        prior = [g for g in (sched.get(k) or []) if g[0] < d]
        if (prior and prior[-1][3] > prior[-1][4] and prior[-1][1] not in members
                and days(prior[-1][0], d) <= MAX_GAP):
            add("QF", k, prior[-1])
        else:
            issues.append(f"{group[k][0]}'s quarterfinal could not be confirmed")

    for k, (name, place) in group.items():
        if not sched.get(k):
            issues.append(f"{name} not found in the {year} schedule")
        elif k not in semi_date and k not in (champ, ru):
            issues.append(f"no semifinal found for {name}")

    if issues:
        report["unmatched"].append({"sport": sport, "season": label, "class": cls, "issues": sorted(set(issues))})
    return games


def build_games(placements, names, report):
    groups = defaultdict(dict)
    for r in placements:
        if r["sport"] in GAME_SPORTS and start_year(r["season"]) >= GAME_SPORTS[r["sport"]]:
            groups[(r["sport"], r["season"], r["class"])][r["key"]] = (r["team"], r["place"])

    all_games = []
    for sport in GAME_SPORTS:
        ratings = load_ratings(sport, names)
        seasons = sorted({s for (sp, s, c) in groups if sp == sport})
        for label in seasons:
            year = start_year(label)
            teams = load_schedule(sport, year)
            if not teams:
                report["missing_schedules"].append(f"{sport} {year}")
                continue
            sched = index_schedule(teams, names)
            rat = ratings.get(year, {})
            classes = sorted(c for (sp, s, c) in groups if sp == sport and s == label)
            for cls in classes:
                for g in find_games(sport, year, label, cls, groups[(sport, label, cls)], sched, report):
                    ra, rb = rat.get(g["a"], {}), rat.get(g["b"], {})
                    all_games.append({
                        "sport": sport, "season": label, "class": cls,
                        "round": g["round"], "date": g["date"],
                        "w": g["a"], "l": g["b"], "l_name": g["b_name"],
                        "ws": g["sa"], "ls": g["sb"],
                        "w_ovr": ra.get("ovr"), "w_rank": ra.get("rank"), "w_crank": ra.get("crank"),
                        "l_ovr": rb.get("ovr"), "l_rank": rb.get("rank"), "l_crank": rb.get("crank"),
                    })
        n = sum(1 for g in all_games if g["sport"] == sport)
        print(f"  {sport}: {n} games")
    return all_games


# ----------------------------------------------------------------- output --
def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    report = {"unmatched": [], "missing_schedules": [], "additions_skipped": []}
    names = Names()

    print("Placements...")
    placements, round_stats = build_placements(names, report)
    print(f"  {len(placements)} placements")

    print("Games...")
    games = build_games(placements, names, report)

    # Team table: key -> [display name, slug or "", has_logo]
    team_names = {}
    for r in placements:
        team_names.setdefault(r["key"], r["team"])
    for g in games:
        team_names.setdefault(g["l"], g["l_name"])
    teams = {}
    for k, nm in team_names.items():
        slug = "" if k.startswith("~") else k
        disp = names.display.get(slug) or nm
        teams[k] = [disp, slug, 1 if slug and slug in names.logos else 0]
    ids = {k: i for i, k in enumerate(sorted(teams, key=lambda k: teams[k][0].lower()))}

    sport_keys = list(SPORTS)
    sid = {s: i for i, s in enumerate(sport_keys)}

    data = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notes": {
            "places": "1 champion, 2 runner-up, 3 third, 4 fourth, 5 other Final Four",
            "ratings": "Ratings and ranks are each team's end-of-season values for that season (they include the postseason).",
            "games": "Rebuilt from season schedules for football (2010+) and boys soccer, volleyball, fall softball, boys and girls basketball (2012+).",
        },
        "sports": [{"key": s, **SPORTS[s], "games_from": GAME_SPORTS.get(s)} for s in sport_keys],
        "rounds": ROUNDS,
        # teams[i] = [name, slug, has_logo]
        "teams": [teams[k] for k in sorted(ids, key=ids.get)],
        # placements: [sport_i, season_display, school_year, class, team_i, place]
        "placements": [
            [sid[r["sport"]], display_season(r["sport"], r["season"]), school_year(r["sport"], r["season"]),
             r["class"], ids[r["key"]], r["place"]]
            for r in placements
        ],
        # games: [sport_i, season_display, class, round, date, win_i, lose_i, win_score, lose_score,
        #         win_ovr, win_rank, win_class_rank, lose_ovr, lose_rank, lose_class_rank]
        "games": [
            [sid[g["sport"]], display_season(g["sport"], g["season"]), g["class"], g["round"], g["date"],
             ids[g["w"]], ids[g["l"]], g["ws"], g["ls"],
             g["w_ovr"], g["w_rank"], g["w_crank"], g["l_ovr"], g["l_rank"], g["l_crank"]]
            for g in sorted(games, key=lambda g: (g["date"], g["sport"]))
        ],
        # round_stats[team_i][sport_key] = {round: [w, l]}
        "round_stats": {str(ids[k]): v for k, v in round_stats.items() if k in ids},
    }

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1, ensure_ascii=False)

    print(f"\nWrote {OUT_PATH} ({os.path.getsize(OUT_PATH) // 1024} KB): "
          f"{len(data['placements'])} placements, {len(data['games'])} games, {len(teams)} teams")
    print(f"Wrote {REPORT_PATH}: {len(report['unmatched'])} class-seasons with issues, "
          f"{len(report['missing_schedules'])} missing schedules")


if __name__ == "__main__":
    main()

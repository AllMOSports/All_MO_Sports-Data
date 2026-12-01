"""All MO Sports - Opponent Finder data builder.

Builds one JSON file per sport for the Opponent Finder page:
    output/opponent_finder/<sport>.json
    output/opponent_finder/index.json      (sport list + build time)

Per team (keyed by school slug):
  * program rating = weighted blend of the last 3 completed seasons
        newest 50% / middle 35% / oldest 15%
    Weights are re-normalized over the seasons a team actually has, so a team
    with only 2 seasons uses 50/35 -> 59/41. off/def/ovr and the league average
    are blended the same way, so projected scores follow the Matchup Predictor:
        team score = league_avg + team_off - opp_def      margin = team_ovr - opp_ovr
  * current class (official where published, otherwise the projected 2026-27 class)
  * weighted-rating rank within class and statewide
  * football only: 2026 regular-season record and class (for the district points estimate)

Head-to-head history for every pair of schools that has met (all seasons we have):
    "h2h": {"slugA|slugB": [games, A_wins, B_wins, ties, last_season, last_date, A_score, B_score]}
    (slugA < slugB alphabetically; scores are from the last meeting)

Drive times are built separately (scripts/Build_Opponent_Finder_Locations.py) because
they need network routing and only change when schools are added.

Usage (from the All_MO_Sports-Data repo root):
    python scripts/Build_Opponent_Finder.py [output/opponent_finder]
Set OF_LOCAL_ROOT=/path/to/folder/with/all/repos to read sibling repos from disk instead of GitHub.

ROLLING OVER TO A NEW YEAR
    Edit SEASONS below: each sport lists its 3 most recent COMPLETED seasons, newest first,
    with where to read each one. Add the newest season and drop the oldest.
"""
import csv, datetime, io, json, os, re, sys, urllib.request

OUT = sys.argv[1] if len(sys.argv) > 1 else 'output/opponent_finder'
LOCAL = os.environ.get('OF_LOCAL_ROOT', '')
RAW = 'https://raw.githubusercontent.com/AllMOSports/{repo}/main/{path}'
THIS_REPO = 'All_MO_Sports-Data'
WEIGHTS = [0.50, 0.35, 0.15]
HIST = 'output/mshsaa_historical_records/'

# Rating sources: ('hist', repo, path) = multi-season history file with a seasons[] list,
#                 ('flat', repo, path) = one season's ratings file with a teams[] list.
_FB_H = ('hist', THIS_REPO, HIST + 'football/Football_Ratings_History_2010-2025.json')
_BS_H = ('hist', THIS_REPO, HIST + 'boys_soccer/Boys_Soccer_Ratings_History_2012-2025.json')
_GV_H = ('hist', THIS_REPO, HIST + 'girls_volleyball/Girls_Volleyball_Ratings_History_2012-2026.json')
_FS_H = ('hist', THIS_REPO, HIST + 'fall_softball/Fall_Softball_Ratings_History_2012-2026.json')
_BB_H = ('hist', THIS_REPO, HIST + 'boys_basketball/Boys_Basketball_Ratings_History_2012-2025.json')
_GB_H = ('hist', THIS_REPO, HIST + 'girls_basketball/girls_basketball_ratings_history_2012-2025.json')

SEASONS = {   # newest first
    'football':         [(2026, ('flat', 'football-ratings-2026', 'football_ratings_2026.json')), (2025, _FB_H), (2024, _FB_H)],
    'boys_soccer':      [(2026, ('flat', 'Boys_Soccer_Ratings_2026', 'boys_soccer_ratings_2026.json')), (2025, _BS_H), (2024, _BS_H)],
    'girls_volleyball': [(2026, _GV_H), (2025, _GV_H), (2024, _GV_H)],
    'fall_softball':    [(2026, _FS_H), (2025, _FS_H), (2024, _FS_H)],
    'boys_basketball':  [(2025, _BB_H), (2024, _BB_H), (2023, _BB_H)],
    'girls_basketball': [(2025, _GB_H), (2024, _GB_H), (2023, _GB_H)],
    'baseball':         [(y, ('flat', 'baseball-ratings', f'seasons/{y}/ratings.json')) for y in (2026, 2025, 2024)],
    'girls_soccer':     [(2026, ('flat', 'Girls-Soccer-Ratings', 'ratings.json'))],        # only 2026 so far
    'spring_softball':  [(2026, ('flat', 'Spring-Softball-Rankings', 'ratings.json'))],    # only 2026 so far
}

SPORTS = {   # label, classifications.json key, two-year season label (basketball), unit
    'football':         ('Football',         'Football',         False, 'pts'),
    'boys_soccer':      ('Boys Soccer',      'Boys Soccer',      False, 'goals'),
    'girls_volleyball': ('Girls Volleyball', 'Girls Volleyball', False, 'sets'),
    'fall_softball':    ('Fall Softball',    'Fall Softball',    False, 'runs'),
    'boys_basketball':  ('Boys Basketball',  'Boys Basketball',  True,  'pts'),
    'girls_basketball': ('Girls Basketball', 'Girls Basketball', True,  'pts'),
    'baseball':         ('Baseball',         'Baseball',         False, 'runs'),
    'girls_soccer':     ('Girls Soccer',     'Girls Soccer',     False, 'goals'),
    'spring_softball':  ('Spring Softball',  'Spring Softball',  False, 'runs'),
}

# Sports the page shows right now (fall + winter). Spring sports stay configured above and can be
# switched back on by adding them here once they have more seasons of ratings and game history.
ACTIVE = ['football', 'boys_soccer', 'girls_volleyball', 'fall_softball', 'boys_basketball', 'girls_basketball']

# Official classes, used before the projected classes in classifications.json.
# The newest season's ratings file classes come next (fall 2026 files carry official 2026-27 classes).
OFFICIAL_CLASSES = 'classifications_2026-2027.json'   # Boys/Girls Basketball blocks
PROJECTED_CLASSES = 'classifications.json'             # all 9 sports, projected 2026-27
# Sports whose newest-season ratings file already uses the official classes for the upcoming
# school year (fall 2026 = 2026-27). Spring/basketball ratings files carry LAST year's classes.
OFFICIAL_FROM_RATINGS = {'football', 'boys_soccer', 'girls_volleyball', 'fall_softball'}

# Football district points estimate: regular-season records from this file
FB_DISTRICT_POINTS = ('football-ratings-2026', 'district_points_2026.json')


# ------------------------------------------------------------------ io
def load(repo, path, as_json=True):
    if repo == THIS_REPO and not LOCAL:
        p = path
    elif LOCAL:
        p = os.path.join(LOCAL, repo, path)
    else:
        p = None
    try:
        if p is not None:
            if not os.path.exists(p):
                return None
            with open(p, encoding='utf-8') as f:
                return json.load(f) if as_json else f.read()
        with urllib.request.urlopen(RAW.format(repo=repo, path=path), timeout=90) as r:
            txt = r.read().decode('utf-8')
            return json.loads(txt) if as_json else txt
    except Exception as e:
        print(f'  skip {repo}/{path}: {e}')
        return None


_cache = {}


def load_cached(repo, path):
    k = (repo, path)
    if k not in _cache:
        _cache[k] = load(repo, path)
    return _cache[k]


# ------------------------------------------------------------------ school identity
SCH = json.load(open('output/schools.json', encoding='utf-8'))['schools']
SLUG = {}
for slug, v in SCH.items():
    for k in ('mshsaa_name', 'name'):
        if v.get(k):
            SLUG[v[k].lower()] = slug
for name, slug in (json.load(open('school_aliases.json', encoding='utf-8')) or {}).items():
    SLUG[name.lower()] = slug
_ALIAS_NAMES = load(THIS_REPO, 'Aliases.json') or {}   # "lowercase alias" -> "School Name"
NAME = {s: (v.get('name') or v.get('mshsaa_name') or s) for s, v in SCH.items()}


def _slugify(s):
    s = s.lower().replace('&', 'and')
    s = re.sub(r"[.'()]", '', s)
    return re.sub(r'[^a-z0-9]+', '-', s).strip('-')


def slug_of(name):
    """School slug for a team name (co-ops credit the host school). None if not a known MO school."""
    if not name:
        return None
    n = name.strip()
    low = n.lower()
    for cand in (low, low.split(' with ')[0].strip()):
        if cand in SLUG:
            return SLUG[cand]
        if cand in _ALIAS_NAMES:
            a = _ALIAS_NAMES[cand].lower()
            if a in SLUG:
                return SLUG[a]
        s = _slugify(cand)
        if s in SCH:
            return s
    return None


# ------------------------------------------------------------------ classes
def class_map(sport):
    label, ckey, _, _ = SPORTS[sport]
    out = {}
    proj = load(THIS_REPO, PROJECTED_CLASSES) or {}
    for t in (proj.get('sports', {}).get(ckey, {}) or {}).get('teams', []):
        s = slug_of(t.get('name'))
        if s and t.get('class'):
            out[s] = (int(t['class']), 'projected')
    # fall sports: the 2026 ratings files carry the official 2026-27 classes
    yr, src = SEASONS[sport][0]
    if sport in OFFICIAL_FROM_RATINGS:
        for t in season_teams(src, yr):
            s = slug_of(t.get('school'))
            if s and t.get('classification'):
                out[s] = (int(t['classification']), 'official')
    off = load(THIS_REPO, OFFICIAL_CLASSES) or {}
    for t in (off.get('sports', {}).get(ckey, {}) or {}).get('teams', []):
        s = slug_of(t.get('name'))
        if s and t.get('class'):
            out[s] = (int(t['class']), 'official')
    return out


# ------------------------------------------------------------------ ratings
def season_teams(src, year):
    kind, repo, path = src
    d = load_cached(repo, path)
    if not d:
        return []
    if kind == 'flat':
        return d.get('teams', [])
    for s in d.get('seasons', []):
        if s.get('year') == year:
            return s.get('teams', [])
    return []


def season_league_avg(src, year):
    kind, repo, path = src
    d = load_cached(repo, path) or {}
    if kind == 'flat':
        return d.get('league_average')
    for s in d.get('seasons', []):
        if s.get('year') == year:
            return s.get('league_average')
    return None


def build_ratings(sport):
    per = {}          # slug -> list of (weight_index, team_row)
    years_used = []
    lg = []
    for i, (yr, src) in enumerate(SEASONS[sport]):
        teams = season_teams(src, yr)
        if not teams:
            print(f'  {sport} {yr}: no ratings found')
            continue
        years_used.append(yr)
        la = season_league_avg(src, yr)
        if la is not None:
            lg.append((WEIGHTS[i], la))
        for t in teams:
            s = slug_of(t.get('school'))
            if not s or t.get('ovr_rating') is None:
                continue
            row = per.setdefault(s, {})
            prev = row.get(i)
            if prev is None or t['ovr_rating'] > prev['ovr_rating']:   # a school with two teams keeps the better one
                row[i] = t
    league = round(sum(w * v for w, v in lg) / sum(w for w, _ in lg), 2) if lg else None
    out = {}
    for s, rows in per.items():
        wsum = sum(WEIGHTS[i] for i in rows)
        def blend(key):
            vals = [(WEIGHTS[i], r.get(key)) for i, r in rows.items() if r.get(key) is not None]
            if not vals:
                return None
            return round(sum(w * v for w, v in vals) / sum(w for w, _ in vals), 2)
        newest = rows[min(rows)]
        out[s] = {
            'ovr': round(sum(WEIGHTS[i] * r['ovr_rating'] for i, r in rows.items()) / wsum, 2),
            'off': blend('off_rating'),
            'def': blend('def_rating'),
            'yrs': sorted((SEASONS[sport][i][0] for i in rows), reverse=True),
            'team': newest.get('school'),
        }
    return out, league, years_used


# ------------------------------------------------------------------ program history (for the outlook)
def history_sources(sport):
    """Every season with ratings: all years in the sport's history file plus newer single-season files."""
    srcs = {}
    for yr, src in SEASONS[sport]:
        if src[0] == 'hist':
            d = load_cached(src[1], src[2]) or {}
            for se in d.get('seasons', []):
                if se.get('year') is not None:
                    srcs.setdefault(se['year'], src)
    for yr, src in SEASONS[sport]:
        if src[0] == 'flat':
            srcs[yr] = src
    return dict(sorted(srcs.items()))


def build_history(sport):
    """slug -> {year: ovr}"""
    out = {}
    for yr, src in history_sources(sport).items():
        best = {}
        for t in season_teams(src, yr):
            sl = slug_of(t.get('school'))
            if sl and t.get('ovr_rating') is not None:
                if sl not in best or t['ovr_rating'] > best[sl]:
                    best[sl] = t['ovr_rating']
        for sl, v in best.items():
            out.setdefault(sl, {})[yr] = round(v, 2)
    return out


# ------------------------------------------------------------------ games (head-to-head)
def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def games_from_schedule_file(d, season):
    out = []
    for team, sched in (d or {}).get('teams', {}).items():
        for g in sched:
            ts, os_ = _int(g.get('team_score')), _int(g.get('opp_score'))
            if g.get('opponent') and ts is not None and os_ is not None:
                out.append((season, g.get('date') or '', team, ts, g['opponent'], os_))
    return out


def games_from_flat(rows, season):
    out = []
    for x in rows or []:
        if x.get('forfeit'):
            continue
        s1, s2 = _int(x.get('score1')), _int(x.get('score2'))
        if s1 is not None and s2 is not None:
            out.append((season, x.get('date') or '', x['team1'], s1, x['team2'], s2))
    return out


def games_from_scoreboard_csv(txt, season):
    out = []
    for r in csv.DictReader(io.StringIO(txt or '')):
        s1, s2 = _int(r.get('Home Score')), _int(r.get('Away Score'))
        if s1 is not None and s2 is not None:
            out.append((season, r.get('Date') or '', r.get('Home Team'), s1, r.get('Away Team'), s2))
    return out


def games_from_baseball_cache(d, season):
    out = []
    for _, rows in (d or {}).items():
        for r in rows:
            if len(r) >= 5 and _int(r[2]) is not None and _int(r[4]) is not None:
                out.append((season, r[0], r[1], int(r[2]), r[3], int(r[4])))
    return out


def load_games(sport):
    g = []
    if sport == 'football':
        for y in range(2010, 2026):
            g += games_from_schedule_file(load(THIS_REPO, f'output/football_schedule_{y}.json'), y)
        g += games_from_flat(load('football-ratings-2026', 'football_games_2026_all.json'), 2026)
    elif sport == 'boys_basketball':
        for y in range(2012, 2026):
            g += games_from_schedule_file(load(THIS_REPO, f'output/boys_basketball_schedule_{y}-{y + 1}.json'), y)
        g += games_from_flat(load('Boys_Basketball_Ratings_2026-2027', 'boys_basketball_games_2026_all.json'), 2026)
    elif sport == 'girls_basketball':
        for y in range(2012, 2026):
            g += games_from_scoreboard_csv(load(f'Girls_Basketball_Ratings_{y}-{y + 1}', f'girls_basketball_scoreboard_{y}.csv', as_json=False), y)
        g += games_from_flat(load('Girls_Basketball_Ratings_2026-2027', 'girls_basketball_games_2026_all.json'), 2026)
    elif sport in ('boys_soccer', 'girls_volleyball', 'fall_softball'):
        repo = {'boys_soccer': 'Boys_Soccer_Ratings_2026', 'girls_volleyball': 'Girls_Volleyball_Ratings_2026',
                'fall_softball': 'Fall_Softball_Ratings_2026'}[sport]
        for y in range(2012, 2026):
            g += games_from_schedule_file(load(THIS_REPO, f'output/{sport}_schedule_{y}.json'), y)
        g += games_from_flat(load(repo, f'{sport}_games_2026_all.json'), 2026)
    elif sport == 'baseball':
        for y in range(2013, 2027):
            g += games_from_baseball_cache(load('baseball-ratings', f'seasons/{y}/games_cache.json'), y)
    return g   # girls soccer / spring softball: no game history yet


def build_h2h(sport):
    """-> (h2h, records) ; records = {slug: {season: [wins, losses, ties]}}"""
    games = load_games(sport)
    seen = set()
    h2h, rec = {}, {}
    unknown = set()
    n = 0
    for season, date, t1, s1, t2, s2 in games:
        a, b = slug_of(t1), slug_of(t2)
        if a == b:
            continue
        na, nb = (a or 'x:' + (t1 or '')), (b or 'x:' + (t2 or ''))
        if na > nb:
            na, nb, a, b, s1, s2 = nb, na, b, a, s2, s1
        key = (season, date[:10], na, nb, s1, s2)
        if key in seen:             # schedule files list every game twice
            continue
        seen.add(key)
        n += 1
        for me, ms, os_ in ((a, s1, s2), (b, s2, s1)):
            if me:
                r = rec.setdefault(me, {}).setdefault(season, [0, 0, 0])
                r[0 if ms > os_ else (1 if ms < os_ else 2)] += 1
        if not a or not b:
            unknown.add(t1 if not a else t2)
            continue
        r = h2h.setdefault(f'{a}|{b}', [0, 0, 0, 0, 0, '', 0, 0])
        r[0] += 1
        if s1 > s2:
            r[1] += 1
        elif s2 > s1:
            r[2] += 1
        else:
            r[3] += 1
        if (season, date) >= (r[4], r[5]):
            r[4], r[5], r[6], r[7] = season, date[:10], s1, s2
    print(f'  {sport}: {n} games, {len(h2h)} matchups'
          + (f' ({len(unknown)} out-of-state/unmatched names: not in head-to-head)' if unknown else ''))
    return h2h, rec


# ------------------------------------------------------------------ football extras
def football_records():
    d = load(*FB_DISTRICT_POINTS) or {}
    out = {}
    for rows in d.values():
        for r in rows:
            s = slug_of(r.get('team'))
            rec = r.get('record') or {}
            if s:
                out[s] = [rec.get('wins', 0), rec.get('losses', 0)]
    return out


# ------------------------------------------------------------------ main
def rank_within(items, key):
    items = sorted(items, key=lambda kv: -kv[1][key])
    r, prev, out = 0, None, {}
    for i, (s, v) in enumerate(items):
        if v[key] != prev:
            r, prev = i + 1, v[key]
        out[s] = r
    return out


def logo_for(slug):
    for name in (f'{slug}.png', NAME.get(slug, '').replace(' ', '_') + '.png'):
        if name != '.png' and os.path.exists(os.path.join('logos_main2', name)):
            return name
    return None


def season_label(sport, y):
    return f'{y}-{str(y + 1)[2:]}' if SPORTS[sport][2] else str(y)


def main():
    os.makedirs(OUT, exist_ok=True)
    have_logos = os.path.isdir('logos_main2')
    index = []
    for sport in ACTIVE:
        label, _, _, unit = SPORTS[sport]
        print(f'{label}:')
        ratings, league, years = build_ratings(sport)
        if not ratings:
            print('  no ratings, skipped')
            continue
        classes = class_map(sport)
        teams = {}
        for s, r in ratings.items():
            if s not in classes:          # not in a current classification -> program not active
                continue
            c, basis = classes[s]
            t = {'n': NAME.get(s, r['team']), 'tm': r['team'], 'c': c, 'ovr': r['ovr'], 'off': r['off'],
                 'def': r['def'], 'yrs': r['yrs']}
            if basis != 'official':
                t['cp'] = 1                   # class is projected
            if have_logos:
                lg = logo_for(s)
                if lg:
                    t['logo'] = lg
            teams[s] = t
        state_rank = rank_within(teams.items(), 'ovr')
        for c in {t['c'] for t in teams.values()}:
            cr = rank_within([(s, t) for s, t in teams.items() if t['c'] == c], 'ovr')
            for s, r in cr.items():
                teams[s]['cr'] = r
        for s, r in state_rank.items():
            teams[s]['sr'] = r
        class_sizes = {}
        for t in teams.values():
            class_sizes[t['c']] = class_sizes.get(t['c'], 0) + 1
        if sport == 'football':
            recs = football_records()
            for s, t in teams.items():
                if s in recs:
                    t['rec'] = recs[s]
        h2h, records = build_h2h(sport)
        hist = build_history(sport)
        for sl, t in teams.items():
            hy = hist.get(sl, {})
            rows = []
            for yr in sorted(hy):
                r = records.get(sl, {}).get(yr)
                rows.append([yr, hy[yr]] + ([r[0], r[1]] + ([r[2]] if r[2] else []) if r else []))
            t['hist'] = rows                    # [season, ovr, wins, losses(, ties)]
        h2h_years = sorted({v[4] for v in h2h.values()}) if h2h else []
        out = {
            'sport': sport, 'label': label, 'unit': unit,
            'generated': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'seasons': [season_label(sport, y) for y in years],
            'weights': WEIGHTS[:len(SEASONS[sport])],
            'league_avg': league,
            'class_sizes': {str(k): v for k, v in sorted(class_sizes.items())},
            'h2h_since': season_label(sport, h2h_years[0]) if h2h_years else None,
            'teams': dict(sorted(teams.items())),
            'h2h': h2h,
        }
        with open(os.path.join(OUT, f'{sport}.json'), 'w', encoding='utf-8') as f:
            json.dump(out, f, separators=(',', ':'))
        print(f'  {len(teams)} teams, seasons {out["seasons"]}, league avg {league}, '
              f'history {min(y for t in teams.values() for y, *_ in t["hist"])}-{max(y for t in teams.values() for y, *_ in t["hist"])}, '
              f'{sum(1 for t in teams.values() if len(t["hist"]) >= 5)} teams with 5+ seasons')
        index.append({'key': sport, 'label': label, 'teams': len(teams), 'seasons': out['seasons'],
                      'h2h': bool(h2h)})
    with open(os.path.join(OUT, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump({'generated': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                   'sports': index}, f, indent=1)


if __name__ == '__main__':
    main()

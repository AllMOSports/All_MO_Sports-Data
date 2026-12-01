"""All MO Sports - Opponent Finder school locations + drive times.

Run this from GitHub Actions (it needs the NCES and OSRM websites). It only does real
work for schools that are new or whose location changed, so re-runs are quick.

1. LOCATIONS for every school in output/schools.json, in this order:
     a. output/opponent_finder/coord_overrides.json   {"slug": [lat, lon]}   (your manual fixes win)
     b. street addresses, geocoded with the Census batch geocoder (same as the bracket optimizer):
          football-ratings-2026/football_school_addresses.csv
          football-ratings-2026/basketball_school_addresses.csv
          output/opponent_finder/extra_school_addresses.csv   (add any school here: team,street,city,zip)
        Later files win when two list the same school.
     c. football-ratings-2026/school_coords.json      (the bracket optimizer's existing Census geocodes)
     d. NCES EDGE school geocodes (public + private school files, Missouri only), matched by name
     e. the ZIP-code center from an address file (PO Boxes / rural routes the Census can't place)
   -> output/opponent_finder/school_locations.json
   -> output/opponent_finder/school_locations_review.csv   (every school, with how it was located;
      sort by 'check' to see which ones to eyeball; fix any by adding them to coord_overrides.json)

2. DRIVE TIMES from OSRM (same router as the bracket optimizer) for every pair of schools
   within ~170 straight-line miles, scaled by the drive-time factor from calibration.csv
   (your Google Maps checks), kept up to MAX_MINUTES.
   -> output/opponent_finder/drive_times.json
        {"factor": f, "max_minutes": 150, "s": [slugs...], "d": {"slug": [[index, minutes], ...]}}
   Raw OSRM seconds are cached in output/opponent_finder/drive_cache.json.

Usage (from the All_MO_Sports-Data repo root):
    pip install requests openpyxl dbfread
    python scripts/Build_Opponent_Finder_Locations.py
Set OSRM_URL to use your own OSRM server (default: the public demo server).
"""
import csv, io, json, math, os, re, statistics, sys, time, zipfile

import requests

OUT = 'output/opponent_finder'
MAX_MINUTES = 150            # keep pairs up to 2.5 h (the page caps the slider at 2.5 h)
PREFILTER_MILES = 170        # straight-line distance worth asking OSRM about
OSRM_URL = os.environ.get('OSRM_URL', 'https://router.project-osrm.org').rstrip('/')
OSRM_CHUNK = 50
RAW = 'https://raw.githubusercontent.com/AllMOSports/{repo}/main/{path}'
NCES_FILES = [
    'https://nces.ed.gov/programs/edge/data/EDGE_GEOCODE_PUBLICSCH_2425.zip',
    'https://nces.ed.gov/programs/edge/data/EDGE_GEOCODE_PRIVATESCH_2324.zip',
]
CENSUS_BATCH = 'https://geocoding.geo.census.gov/geocoder/locations/addressbatch'
ADDRESS_FILES = [
    ('football-ratings-2026', 'football_school_addresses.csv'),
    ('football-ratings-2026', 'basketball_school_addresses.csv'),
    (None, os.path.join(OUT, 'extra_school_addresses.csv')),
]
LOC_PATH = os.path.join(OUT, 'school_locations.json')
OVERRIDES_PATH = os.path.join(OUT, 'coord_overrides.json')
CACHE_PATH = os.path.join(OUT, 'drive_cache.json')


def log(*a):
    print(*a, flush=True)


def load_json(p, default=None):
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(p, obj, compact=False):
    with open(p, 'w', encoding='utf-8') as f:
        if compact:
            json.dump(obj, f, separators=(',', ':'))
        else:
            json.dump(obj, f, indent=1)


def fetch_raw(repo, path, as_json=True):
    r = requests.get(RAW.format(repo=repo, path=path), timeout=90)
    r.raise_for_status()
    return r.json() if as_json else r.text


# ------------------------------------------------------------------ schools
SCH = json.load(open('output/schools.json', encoding='utf-8'))['schools']
SLUG = {}
for slug, v in SCH.items():
    for k in ('mshsaa_name', 'name'):
        if v.get(k):
            SLUG[v[k].lower()] = slug
for name, slug in (load_json('school_aliases.json', {}) or {}).items():
    SLUG[name.lower()] = slug


def slug_of(name):
    low = (name or '').strip().lower()
    for cand in (low, low.split(' with ')[0].strip()):
        if cand in SLUG:
            return SLUG[cand]
        s = re.sub(r'[^a-z0-9]+', '-', re.sub(r"[.'()]", '', cand.replace('&', 'and'))).strip('-')
        if s in SCH:
            return s
    return None


def display_name(slug):
    v = SCH[slug]
    return v.get('mshsaa_name') or v.get('name') or slug


# ------------------------------------------------------------------ NCES matching
STOP = {'high', 'school', 'senior', 'sr', 'junior', 'jr', 'hs', 'the', 'campus', 'h', 's'}
TOKEN_MAP = {'st': 'saint', 'mt': 'mount', 'ft': 'fort', 'n': 'north', 's': 'south', 'e': 'east',
             'w': 'west', 'co': 'county', 'cty': 'county', 'acad': 'academy', 'chr': 'christian',
             'prep': 'preparatory', 'r': 'r'}
NOT_HS = ('MIDDLE', 'ELEM', 'PRIMARY', 'INTERMEDIATE', 'ALTERNATIVE', 'VIRTUAL', 'ONLINE', 'EARLY',
          'PRESCHOOL', 'KINDERGARTEN', 'CAREER', 'TECHNICAL', 'VOCATIONAL', 'JUVENILE', 'DETENTION', 'TREATMENT',
          'AMISH', 'MENNONITE', 'PAROCHIAL', 'MONTESSORI', 'GRADE SCHOOL')
MATCH_VERSION = 3            # bump to force every NCES match to be redone
MIN_SCORE = 5


def tokens(s):
    s = (s or '').lower().replace('&', ' and ')
    s = re.sub(r"[^a-z0-9 ]+", ' ', s)
    out = []
    for t in s.split():
        t = TOKEN_MAP.get(t, t)
        if t not in STOP:
            out.append(t)
    return out


def split_city(name):
    """'Central (Springfield)' -> ('Central', 'springfield')"""
    m = re.match(r'^(.*?)\s*\(([^)]+)\)\s*$', name or '')
    if m:
        return m.group(1), m.group(2).strip().lower()
    return name, None


def _col(header, *names):
    up = [h.upper().strip() if isinstance(h, str) else '' for h in header]
    for n in names:
        if n in up:
            return up.index(n)
    return None


NEED_COLS = (('NAME', 'SCH_NAME', 'SCHNAM'), ('STATE', 'LSTATE', 'STABR'),
             ('LAT', 'LATCOD', 'LATITUDE'), ('LON', 'LONCOD', 'LONGITUDE'))


def _has_cols(header):
    return all(_col(header, *names) is not None for names in NEED_COLS)


def _text_rows(raw):
    txt = raw.decode('utf-8-sig', errors='replace')
    first = txt.split('\n', 1)[0]
    delim = max(['|', '\t', ',', ';'], key=first.count)   # NCES text files are usually pipe- or tab-delimited
    return list(csv.reader(io.StringIO(txt), delimiter=delim))


def _rows_from_zip(content):
    """Return the rows of the first data file in the zip that has name/state/lat/lon columns."""
    z = zipfile.ZipFile(io.BytesIO(content))
    names = sorted(z.namelist(), key=lambda n: -z.getinfo(n).file_size)   # biggest first
    tried = []
    for n in names:
        low = n.lower()
        try:
            if low.endswith(('.csv', '.txt', '.tab')):
                rows = _text_rows(z.read(n))
            elif low.endswith('.xlsx'):
                import openpyxl
                wb = openpyxl.load_workbook(io.BytesIO(z.read(n)), read_only=True)
                rows = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
            elif low.endswith('.dbf'):
                import dbfread, tempfile
                with tempfile.NamedTemporaryFile(suffix='.dbf', delete=False) as tf:
                    tf.write(z.read(n))
                t = dbfread.DBF(tf.name, encoding='latin-1')
                rows = [t.field_names] + [list(r.values()) for r in t]
            else:
                continue
        except Exception as e:
            tried.append(f'{n} ({e})')
            continue
        # the header may not be the first row (title rows in some spreadsheets)
        for i, row in enumerate(rows[:10]):
            if _has_cols(row):
                log(f'  using {n} ({len(rows) - i - 1} rows)')
                return rows[i:]
        tried.append(f'{n} (columns: {[c for c in (rows[0] if rows else [])][:12]})')
    raise RuntimeError('no file with NAME/STATE/LAT/LON columns; tried: ' + '; '.join(tried))


def load_nces():
    recs = []
    for url in NCES_FILES:
        try:
            log(f'Downloading {url} ...')
            r = requests.get(url, timeout=300)
            r.raise_for_status()
            rows = _rows_from_zip(r.content)
        except Exception as e:
            log(f'  ! could not read {url}: {e}')
            continue
        h = rows[0]
        ci = {k: _col(h, *v) for k, v in {
            'name': ('NAME', 'SCH_NAME', 'SCHNAM'), 'street': ('STREET', 'LSTREET1'),
            'city': ('CITY', 'LCITY'), 'state': ('STATE', 'LSTATE', 'STABR'),
            'lat': ('LAT', 'LATCOD', 'LATITUDE'), 'lon': ('LON', 'LONCOD', 'LONGITUDE')}.items()}
        if None in (ci['name'], ci['state'], ci['lat'], ci['lon']):
            log(f'  ! unexpected columns in {url}: {h[:20]}')
            continue
        n0 = len(recs)
        for row in rows[1:]:
            try:
                if str(row[ci['state']]).strip().upper() != 'MO':
                    continue
                recs.append({'name': str(row[ci['name']]).strip(),
                             'city': str(row[ci['city']]).strip() if ci['city'] is not None else '',
                             'street': str(row[ci['street']]).strip() if ci['street'] is not None else '',
                             'lat': float(row[ci['lat']]), 'lon': float(row[ci['lon']])})
            except (TypeError, ValueError, IndexError):
                continue
        log(f'  {len(recs) - n0} Missouri schools')
    for r in recs:
        r['tok'] = set(tokens(r['name']))
        r['up'] = r['name'].upper()
        r['city_l'] = r['city'].lower()
    return recs


def _city(c):
    c = (c or '').lower().replace('.', '').replace('saint ', 'st ').replace(' jct', ' junction')
    return re.sub(r'\s+', ' ', c).strip()


def same_city(a, b):
    """'conception' ~ 'conception junction', 'st louis' ~ 'saint louis'"""
    a, b = _city(a), _city(b)
    return a == b or b.startswith(a + ' ') or a.startswith(b + ' ')


def match_nces(name, nces):
    """Best NCES record for an MSHSAA school name -> (record, score, note) or (None, 0, reason)."""
    base, city_hint = split_city(name.split(' with ')[0])
    want = set(tokens(base))
    if not want:
        return None, 0, 'no name tokens'
    base_l = ' '.join(tokens(base))
    cands = []
    for r in nces:
        named = want <= r['tok']
        town = base_l == r['city_l']          # school named for its town ("Adrian")
        if not named and not town:
            continue
        sc = 0.0
        if named:
            sc += 6 - 0.5 * len(r['tok'] - want)
        if 'HIGH' in r['up'] or 'SR.' in r['up'] or ' HS' in r['up'] or 'SECONDARY' in r['up']:
            sc += 3
        if any(w in r['up'] for w in NOT_HS):
            sc -= 6
        if city_hint:
            if not same_city(city_hint, r['city_l']):
                continue                 # 'Notre Dame (Cape Girardeau)' must be in Cape Girardeau
            sc += 5
        elif base_l == r['city_l']:
            sc += 2
        if not named:
            sc -= 3          # same town, but the name doesn't say so
        cands.append((sc, r))
    if not cands:
        return None, 0, 'no NCES match'
    cands.sort(key=lambda x: -x[0])
    best_sc, best = cands[0]
    if best_sc < MIN_SCORE:
        return None, best_sc, f'weak match only ({best["name"]}, {best["city"]})'
    note = ''
    if len(cands) > 1 and cands[1][0] >= best_sc - 1 and (
            abs(cands[1][1]['lat'] - best['lat']) + abs(cands[1][1]['lon'] - best['lon']) > 0.05):
        note = f'close call vs {cands[1][1]["name"]} ({cands[1][1]["city"]})'
    return best, best_sc, note


# ------------------------------------------------------------------ street addresses
PO_BOX = re.compile(r'\b(P\.?\s*O\.?\s*BOX|BOX\s+\d|RR\s*\d|RURAL ROUTE|HC\s*\d)', re.I)


def load_addresses():
    """slug -> address row (street, city, zip, zip_lat, zip_lon) from every address file that exists."""
    out, unmatched = {}, []
    for repo, path in ADDRESS_FILES:
        try:
            if repo is None:
                if not os.path.exists(path):
                    continue
                txt = open(path, encoding='utf-8-sig').read()
            else:
                txt = fetch_raw(repo, path, as_json=False)
        except Exception as e:
            log(f'  (no {path}: {e})')
            continue
        n = 0
        for r in csv.DictReader(io.StringIO(txt)):
            r = {k.strip().lower(): (v or '').strip() for k, v in r.items() if k}
            name = r.get('team') or r.get('school') or ''
            s = r.get('slug') or slug_of(name)
            if not s or s not in SCH:
                if name:
                    unmatched.append(name)
                continue
            if not r.get('street') or not r.get('city'):
                continue
            out[s] = r
            n += 1
        log(f'  {path}: {n} schools')
    if unmatched:
        log(f'  {len(unmatched)} address rows did not match a school slug: {unmatched[:15]}')
    return out


def addr_key(a):
    return f"{a['street']}|{a['city']}|{a.get('zip', '')}".upper()


def census_geocode(rows):
    """{slug: address row} -> {slug: (lat, lon, matched_address)} for addresses the Census can place."""
    found = {}
    items = list(rows.items())
    for start in range(0, len(items), 1000):
        batch = items[start:start + 1000]
        buf = io.StringIO()
        w = csv.writer(buf)
        for i, (s, a) in enumerate(batch):
            w.writerow([i, a['street'], a['city'], a.get('state') or 'MO', a.get('zip', '')])
        text = ''
        for attempt in range(3):
            try:
                r = requests.post(CENSUS_BATCH, files={'addressFile': ('addr.csv', buf.getvalue(), 'text/csv')},
                                  data={'benchmark': 'Public_AR_Current'}, timeout=300)
                r.raise_for_status()
                text = r.text
                break
            except Exception as e:
                log(f'  Census geocoder attempt {attempt + 1} failed: {e}')
                time.sleep(10)
        for row in csv.reader(io.StringIO(text)):
            if len(row) >= 6 and row[0].isdigit() and row[2] == 'Match' and row[5]:
                s = batch[int(row[0])][0]
                lon, lat = map(float, row[5].split(','))
                found[s] = (lat, lon, row[4])
    return found


# ------------------------------------------------------------------ locations
def build_locations():
    prev = load_json(LOC_PATH, {}) or {}
    overrides = load_json(OVERRIDES_PATH, {}) or {}
    try:
        fb = fetch_raw('football-ratings-2026', 'school_coords.json')
    except Exception as e:
        log(f'! could not load football school_coords.json: {e}')
        fb = {}
    fb_by_slug = {}
    for team, c in fb.items():
        s = slug_of(team)
        if s and s not in fb_by_slug:
            fb_by_slug[s] = c

    log('Address files:')
    addrs = load_addresses()
    # geocode addresses we haven't geocoded before (cached by address in school_locations.json)
    to_geocode = {}
    for s, a in addrs.items():
        if s in overrides:
            continue
        p = prev.get(s, {})
        if p.get('source') == 'census' and p.get('addr') == addr_key(a):
            continue
        if PO_BOX.search(a['street']):
            continue
        to_geocode[s] = a
    geo = {}
    if to_geocode:
        log(f'Geocoding {len(to_geocode)} street addresses with the Census batch geocoder...')
        geo = census_geocode(to_geocode)
        log(f'  {len(geo)} matched')

    loc = {}
    need_nces = []
    for s in SCH:
        a = addrs.get(s)
        p = prev.get(s, {})
        if s in overrides:
            lat, lon = overrides[s]
            loc[s] = {'lat': lat, 'lon': lon, 'source': 'override'}
        elif s in geo:
            lat, lon, m = geo[s]
            loc[s] = {'lat': lat, 'lon': lon, 'source': 'census', 'match': m, 'addr': addr_key(a)}
        elif a is not None and p.get('source') == 'census' and p.get('addr') == addr_key(a):
            loc[s] = p                                   # geocoded on an earlier run
        elif s in fb_by_slug and fb_by_slug[s].get('source') in ('census', 'override'):
            c = fb_by_slug[s]                            # the bracket optimizer's street geocode
            loc[s] = {'lat': c['lat'], 'lon': c['lon'], 'source': 'census', 'match': c.get('matched', '')}
        elif p.get('source', '').startswith('nces') and p.get('v') == MATCH_VERSION:
            loc[s] = p                                   # already matched on an earlier run
        else:
            need_nces.append(s)
    if need_nces:
        log(f'{len(need_nces)} schools need an NCES location')
        nces = load_nces()
        if len(nces) < 1000:
            log(f'! Only {len(nces)} Missouri NCES records loaded (expected ~3,000); skipping NCES matching this run')
            nces = []
        for s in need_nces:
            rec, sc, note = match_nces(display_name(s), nces)
            a = addrs.get(s)
            if rec and a is not None and a.get('city') and not same_city(a['city'], rec['city']):
                note = f'NCES match {rec["name"]} ({rec["city"]}) is not in {a["city"]}'
                rec = None
            if rec:
                loc[s] = {'lat': rec['lat'], 'lon': rec['lon'], 'source': 'nces', 'v': MATCH_VERSION,
                          'match': f'{rec["name"]}, {rec["city"]}', 'score': round(sc, 1)}
                if note:
                    loc[s]['note'] = note
            elif a is not None and a.get('zip_lat') and a.get('zip_lon'):
                loc[s] = {'lat': float(a['zip_lat']), 'lon': float(a['zip_lon']), 'source': 'zip_center',
                          'note': note if note.startswith('NCES match') else (
                              'address is a PO Box / rural route' if PO_BOX.search(a['street']) else 'Census could not place the street address')}
            elif s in fb_by_slug:
                c = fb_by_slug[s]
                loc[s] = {'lat': c['lat'], 'lon': c['lon'], 'source': 'zip_center', 'note': note}
            else:
                loc[s] = {'lat': None, 'lon': None, 'source': 'missing', 'note': note}
    save_json(LOC_PATH, dict(sorted(loc.items())))

    with open(os.path.join(OUT, 'school_locations_review.csv'), 'w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(['check', 'slug', 'school', 'source', 'matched_to', 'lat', 'lon', 'note', 'google_maps'])
        for s, v in sorted(loc.items()):
            check = ''
            if v['source'] == 'missing':
                check = '1 MISSING'
            elif v['source'] == 'zip_center':
                check = '2 ZIP CENTER'
            elif v['source'] == 'nces' and (v.get('note') or v.get('score', 9) < 6):
                check = '3 CHECK'
            gm = f'https://www.google.com/maps?q={v["lat"]},{v["lon"]}' if v['lat'] is not None else ''
            w.writerow([check, s, display_name(s), v['source'], v.get('match', ''), v['lat'], v['lon'],
                        v.get('note', ''), gm])
    counts = {}
    for v in loc.values():
        counts[v['source']] = counts.get(v['source'], 0) + 1
    log(f'Locations: {counts}')
    return loc


# ------------------------------------------------------------------ drive times
def miles(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a['lat'], a['lon'], b['lat'], b['lon']))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(h))


def osrm_table(points, src_idx, dst_idx):
    pts = ';'.join(f'{lon:.5f},{lat:.5f}' for lat, lon in points)
    url = (f'{OSRM_URL}/table/v1/driving/{pts}?annotations=duration'
           f'&sources={";".join(map(str, src_idx))}&destinations={";".join(map(str, dst_idx))}')
    for attempt in range(6):
        try:
            r = requests.get(url, timeout=180)
            if r.status_code == 429:
                raise RuntimeError('rate limited (429)')
            r.raise_for_status()
            js = r.json()
            if js.get('code') != 'Ok':
                raise RuntimeError(js.get('message', js.get('code')))
            return js['durations']
        except Exception as e:
            wait = 15 * (attempt + 1)
            log(f'  OSRM attempt {attempt + 1} failed ({e}); retrying in {wait}s')
            time.sleep(wait)
    sys.exit(f'Could not get drive times from {OSRM_URL}')


def ckey(c):
    return f'{c["lat"]:.5f},{c["lon"]:.5f}'


def build_drive_times(loc):
    have = sorted(s for s, v in loc.items() if v['lat'] is not None)
    cache = load_json(CACHE_PATH, {}) or {}        # "latlon|latlon" -> seconds (direction a->b)
    want = []
    for i, a in enumerate(have):
        for b in have[i + 1:]:
            if miles(loc[a], loc[b]) <= PREFILTER_MILES:
                want.append((a, b))
    missing = [(a, b) for a, b in want
               if f'{ckey(loc[a])}|{ckey(loc[b])}' not in cache or f'{ckey(loc[b])}|{ckey(loc[a])}' not in cache]
    want_set = set(want) | {(b, a) for a, b in want}
    log(f'Drive times: {len(want)} nearby pairs, {len(missing)} not cached yet')
    if missing:
        need = sorted({s for p in missing for s in p})
        chunks = [need[i:i + OSRM_CHUNK] for i in range(0, len(need), OSRM_CHUNK)]
        miss_set = set(missing) | {(b, a) for a, b in missing}
        todo = [(A, B) for ai, A in enumerate(chunks) for B in chunks[ai:]
                if any((a, b) in miss_set for a in A for b in B)]
        log(f'  {len(todo)} OSRM requests')
        for n, (A, B) in enumerate(todo, 1):
            pts_t = A + [t for t in B if t not in A]
            points = [(loc[t]['lat'], loc[t]['lon']) for t in pts_t]
            for src, dst in ((A, B), (B, A)) if A is not B else ((A, A),):
                dur = osrm_table(points, [pts_t.index(t) for t in src], [pts_t.index(t) for t in dst])
                for i, a in enumerate(src):
                    for j, b in enumerate(dst):
                        if (a, b) in want_set and dur[i][j] is not None:   # keep the cache to nearby pairs
                            cache[f'{ckey(loc[a])}|{ckey(loc[b])}'] = round(dur[i][j], 1)
            if n % 10 == 0:
                log(f'  {n}/{len(todo)}')
                save_json(CACHE_PATH, cache, compact=True)
            time.sleep(2)
        save_json(CACHE_PATH, cache, compact=True)

    factor = calibration_factor(loc, cache)
    idx = {s: i for i, s in enumerate(have)}
    d = {s: [] for s in have}
    for a, b in want:
        k1, k2 = f'{ckey(loc[a])}|{ckey(loc[b])}', f'{ckey(loc[b])}|{ckey(loc[a])}'
        if k1 not in cache or k2 not in cache:
            continue
        m = round(max(cache[k1], cache[k2]) / 60 * factor)   # slower direction, like the bracket optimizer
        if m <= MAX_MINUTES:
            d[a].append([idx[b], m])
            d[b].append([idx[a], m])
    for s in d:
        d[s].sort(key=lambda x: x[1])
    save_json(os.path.join(OUT, 'drive_times.json'),
              {'factor': factor, 'max_minutes': MAX_MINUTES, 's': have, 'd': d}, compact=True)
    log(f'Wrote drive_times.json: {len(have)} schools, {sum(len(v) for v in d.values()) // 2} pairs within {MAX_MINUTES} min')


def calibration_factor(loc, cache):
    """Median of (Google Maps minutes / OSRM minutes) over the pairs in calibration.csv."""
    try:
        txt = fetch_raw('football-ratings-2026', 'calibration.csv', as_json=False)
    except Exception as e:
        log(f'  no calibration.csv ({e}); factor 1.0')
        return 1.0
    ratios = []
    for r in csv.DictReader(io.StringIO(txt)):
        if not (r.get('minutes') or '').strip():
            continue
        a, b = slug_of(r['team_a']), slug_of(r['team_b'])
        if not a or not b or loc.get(a, {}).get('lat') is None or loc.get(b, {}).get('lat') is None:
            continue
        k1, k2 = f'{ckey(loc[a])}|{ckey(loc[b])}', f'{ckey(loc[b])}|{ckey(loc[a])}'
        if k1 in cache and k2 in cache:
            ratios.append(float(r['minutes']) / (max(cache[k1], cache[k2]) / 60))
    if not ratios:
        log('  calibration: no usable pairs; factor 1.0')
        return 1.0
    f = round(statistics.median(ratios), 3)
    log(f'  calibration: {len(ratios)} pairs, factor {f} (range {min(ratios):.2f}-{max(ratios):.2f})')
    return f


if __name__ == '__main__':
    os.makedirs(OUT, exist_ok=True)
    build_drive_times(build_locations())

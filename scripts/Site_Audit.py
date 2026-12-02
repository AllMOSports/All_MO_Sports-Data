"""
All MO Sports - daily data audit (Layer 1)
==========================================

Checks the data behind allmosports.com for things that are wrong or contradict each other,
then writes a report and (optionally) emails it. Settings live in audit_config.yaml.

What it checks, per sport in audit_config.yaml:
  1. Records vs MSHSAA     our W-L-T and points for/against (from the games file) vs MSHSAA's
                           official Season Records page
  2. Games                 duplicates, conflicting scores, impossible scores, ties where a sport
                           can't tie, two games in a day, scores on future dates, missing results
  3. Schedule vs games     every team's schedule (what the Sport Detail page shows) matches the
                           games file, and data-repo copies of the schedule match the sport repo
  4. Ratings               OVR = OFF + DEF, ranks in order with no duplicates, every rated team
                           links to a school page (slug), and class/district match the season's
                           official list
  5. Freshness             live sports and daily outputs rebuilt within stale_hours
  6. Dead links            raw.githubusercontent.com URLs in this repo's scripts/configs that 404

Only problems that are NEW since the last run are listed in full at the top of the email; the
rest are summarized. State is kept in output/audit/audit_state.json (commit it).

Usage (from the All_MO_Sports-Data repo root):
  python scripts/Site_Audit.py                 # audit, write output/audit/, no email
  python scripts/Site_Audit.py --email         # also email the report (GMAIL_USER, GMAIL_APP_PASSWORD;
                                               # REPORT_TO optional, defaults to report_to in the config)
  python scripts/Site_Audit.py --dry-run       # don't update the saved state (for testing)

Sport repos are read from GitHub (raw.githubusercontent.com). Set AUDIT_LOCAL_ROOT to a folder
holding local clones of the sport repos to read them from disk instead.
"""

import argparse
import collections
import datetime as dt
import glob
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

import yaml

ORG = "AllMOSports"
RAW = "https://raw.githubusercontent.com/" + ORG + "/{repo}/main/{path}"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "output", "audit")
STATE_FILE = os.path.join(OUT_DIR, "audit_state.json")

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
SEVERITY_LABEL = {"high": "Fix first", "medium": "Worth a look", "low": "FYI"}

# Plain-English name and explanation for each kind of problem (shown in the email).
CHECKS = {
    "feed_error":         ("Data file couldn't be read", "A file the site depends on is missing or isn't valid JSON."),
    "stale":              ("Data not updating", "A live sport's file hasn't been rebuilt recently. Check the nightly workflow / cron-job.org trigger."),
    "record_mismatch":    ("Record or points differ from MSHSAA", "Same number of games as MSHSAA, but W-L-T or points for/against differ: a score is wrong on one side."),
    "missing_games":      ("MSHSAA has games we don't", "MSHSAA's records include more games than our games file."),
    "missing_team":       ("MSHSAA team not in our data", "A team with games on MSHSAA's records isn't in our ratings or games (name mapping?)."),
    "extra_games":        ("We have games MSHSAA doesn't (yet)", "Usually MSHSAA hasn't posted them. Listed only after the grace period."),
    "conflicting_scores": ("Same game, different scores", "The same two teams on the same date appear more than once with different scores."),
    "duplicate_game":     ("Duplicate game", "The same game (same teams, date and score) appears more than once."),
    "impossible_score":   ("Unbelievable score", "A score outside the normal range for the sport (not marked as a forfeit)."),
    "tie_not_allowed":    ("Tie in a sport that can't tie", "A finished game is tied in a sport without ties."),
    "two_games_one_day":  ("Two games on one day", "A team has more than one game on the same date in a sport where that shouldn't happen."),
    "blank_team":         ("Game with a blank team name", "A game is missing one team's name, so it shows up as 'vs None' on a schedule."),
    "self_game":          ("Team plays itself", "A game lists the same team on both sides."),
    "future_score":       ("Score on a future date", "A game dated after today already has a score."),
    "missing_result":     ("Past game with no score", "A game dated a few days ago still has no score (postponed/cancelled, or a missed result)."),
    "schedule_mismatch":  ("Team schedule disagrees with games file", "What a team's schedule shows (Sport Detail, School Report) doesn't match the games file."),
    "copy_out_of_sync":   ("Data-repo copy out of sync", "A copy of a sport file in All_MO_Sports-Data doesn't match the sport repo."),
    "ovr_math":           ("OVR doesn't equal OFF + DEF", "A team's overall rating doesn't add up."),
    "rank_order":         ("Ranks out of order", "OVR ranks don't follow OVR ratings, or two teams share a rank."),
    "unrated_team":       ("Classified team missing from ratings", "A team marked as MSHSAA-classified in the games file has no rating (it won't show in rankings)."),
    "no_slug":            ("Team won't link to a school page", "A rated team doesn't match any school in schools.json or school_aliases.json."),
    "class_mismatch":     ("Classification disagrees", "A team's class in the ratings differs from classifications.json."),
    "dead_url":           ("Dead data link in code", "A script or config in All_MO_Sports-Data points at a raw GitHub URL that returns 404."),
}


# ----------------------------------------------------------------------------- helpers

class Audit:
    def __init__(self, cfg, today, now):
        self.cfg = cfg
        self.today = today
        self.now = now
        self.issues = {}

    def add(self, check, severity, key, text, sport=None, min_age_days=0):
        key = f"{check}:{sport or '-'}:{key}"
        self.issues[key] = {
            "check": check, "severity": severity, "sport": sport,
            "text": text, "min_age_days": min_age_days,
        }


def norm(name):
    return re.sub(r"\s+", " ", str(name or "")).strip().lower()


def coop_key(name):
    """Co-op names list partners in different orders on different pages
    ("A with B, C" vs "A with C, B"); compare them order-free."""
    key = norm(name)
    if " with " not in key:
        return key
    host, rest = key.split(" with ", 1)
    partners = sorted(p.strip() for p in re.split(r",| with | and ", rest) if p.strip())
    return host.strip() + " with " + ", ".join(partners)


def load_sport_file(repo, path, cache={}):
    """Return (data, error). Reads AUDIT_LOCAL_ROOT/repo/path if set, else GitHub."""
    ck = (repo, path)
    if ck in cache:
        return cache[ck]
    local = os.environ.get("AUDIT_LOCAL_ROOT")
    try:
        if local:
            with open(os.path.join(local, repo, path), encoding="utf-8") as f:
                res = (json.load(f), None)
        else:
            url = RAW.format(repo=repo, path=path)
            with urllib.request.urlopen(url, timeout=90) as r:
                res = (json.loads(r.read().decode("utf-8")), None)
    except Exception as e:  # noqa: BLE001 - any failure is reported as a feed error
        res = (None, f"{type(e).__name__}: {e}")
    cache[ck] = res
    return res


def load_local(path):
    try:
        with open(os.path.join(ROOT, path), encoding="utf-8") as f:
            return json.load(f), None
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"


def parse_time(value, default_tz):
    """Parse the timestamp styles used across the repos. Returns aware datetime or None."""
    if not value:
        return None
    s = str(value).strip()
    for fmt in ("%B %d, %Y at %I:%M %p",):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=ZoneInfo(default_tz))
        except ValueError:
            pass
    s = s.replace("Z", "+00:00")
    if re.search(r"[+-]\d{4}$", s):
        s = s[:-2] + ":" + s[-2:]
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=ZoneInfo(default_tz))
    return t


def is_live(scfg, today):
    live = scfg.get("live")
    if not live:
        return False
    start, end = (d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d)) for d in live)
    return start <= today <= end


def scored(g):
    return g.get("score1") is not None and g.get("score2") is not None


def game_label(g):
    s = f" {g['score1']}-{g['score2']}" if scored(g) else ""
    return f"{g.get('date')} {g.get('team1')} vs {g.get('team2')}{s}"


# ----------------------------------------------------------------------------- school lookups

def slug_for(name, slug_by_name):
    """Same matching the site's builders use (build_homepage.slug_for)."""
    key = norm(name)
    if key in slug_by_name:
        return slug_by_name[key]
    if " with " in key:                                  # co-op: the host school
        host = key.split(" with ")[0].strip()
        if host in slug_by_name:
            return slug_by_name[host]
    if key.endswith(")") and " (" in key:                # "Name (Town)" variants
        base = key.rsplit(" (", 1)[0]
        if base in slug_by_name:
            return slug_by_name[base]
    return None


def load_official_classes(scfg):
    """name -> (class, district or None) from the season's official class list."""
    src = scfg.get("official_classes") or {}
    if src.get("repo_file"):
        data, err = load_sport_file(scfg["repo"], src["repo_file"])
        where = f"{scfg['repo']}/{src['repo_file']}"
    elif src.get("data_file"):
        data, err = load_local(src["data_file"])
        where = src["data_file"]
    else:
        return None, None
    if err:
        return None, f"{where}: {err}"
    block = data
    if src.get("label"):
        block = (data.get("sports") or {}).get(src["label"]) or {}
    teams = block.get("teams") if isinstance(block, dict) else block
    out = {}
    for t in teams or []:
        name = t.get("school") or t.get("name")
        cls = t.get("classification", t.get("class"))
        if name is not None:
            out[norm(name)] = (cls, t.get("district"))
    return out, None


def build_school_lookups():
    """Name -> slug, from schools.json + school_aliases.json + Aliases.json."""
    slug_by_name = {}
    schools, _ = load_local("output/schools.json")
    for slug, s in ((schools or {}).get("schools") or {}).items():
        slug_by_name[norm(slug)] = slug
        for f in ("name", "mshsaa_name"):
            if s.get(f):
                slug_by_name[norm(s[f])] = slug
    aliases, _ = load_local("school_aliases.json")
    for name, slug in (aliases or {}).items():
        slug_by_name.setdefault(norm(name), slug)
    # Aliases.json maps alias -> canonical name; resolve through the name table.
    canon, _ = load_local("Aliases.json")
    for alias, name in (canon or {}).items():
        if norm(name) in slug_by_name:
            slug_by_name.setdefault(norm(alias), slug_by_name[norm(name)])
    return slug_by_name


# ----------------------------------------------------------------------------- checks

def team_totals(games):
    """team -> [w, l, t, pf, pa] from scored games."""
    tot = collections.defaultdict(lambda: [0, 0, 0, 0, 0])
    for g in games:
        if not scored(g):
            continue
        for a, sa, sb in ((g["team1"], g["score1"], g["score2"]), (g["team2"], g["score2"], g["score1"])):
            r = tot[a]
            r[3] += sa
            r[4] += sb
            r[0 if sa > sb else 1 if sa < sb else 2] += 1
    return tot


def check_records(audit, sport, scfg, games):
    rec, err = load_local(scfg["season_records"])
    if err:
        audit.add("feed_error", "high", scfg["season_records"], f"{scfg['season_records']}: {err}", sport)
        return
    teams = rec.get("teams") or []
    if not teams:
        return  # MSHSAA page empty (off-season)
    ours = team_totals(games)
    by_norm = {norm(k): k for k in ours}
    by_norm.update({coop_key(k): k for k in ours if coop_key(k) not in by_norm})
    grace = audit.cfg.get("extra_games_grace_days", 4)
    skip = {str(c) for c in scfg.get("skip_mshsaa_classes") or []}
    for t in teams:
        name = t["school"]
        if str(t.get("classification_label")) in skip:
            continue
        key = name if name in ours else by_norm.get(norm(name)) or by_norm.get(coop_key(name))
        ms = (t.get("wins") or 0, t.get("losses") or 0, t.get("ties") or 0)
        ms_gp = sum(ms)
        if key is None:
            if ms_gp:
                audit.add("missing_team", "high", name,
                          f"{name}: MSHSAA shows {ms[0]}-{ms[1]}" + (f"-{ms[2]}" if ms[2] else "")
                          + " but there are no games for this name in our data", sport)
            continue
        w, l, ti, pf, pa = ours[key]
        gp = w + l + ti
        rec_txt = lambda a, b, c: f"{a}-{b}" + (f"-{c}" if c else "")
        if gp == ms_gp:
            diffs = []
            if (w, l, ti) != ms:
                diffs.append(f"record ours {rec_txt(w, l, ti)} vs MSHSAA {rec_txt(*ms)}")
            if t.get("points_for") is not None and (pf, pa) != (t["points_for"], t["points_against"]):
                diffs.append(f"points ours {pf}-{pa} vs MSHSAA {t['points_for']}-{t['points_against']}")
            if diffs:
                audit.add("record_mismatch", "high", key, f"{key}: " + "; ".join(diffs), sport)
        elif gp < ms_gp:
            audit.add("missing_games", "medium", key,
                      f"{key}: MSHSAA has {ms_gp} games ({rec_txt(*ms)}), we have {gp} ({rec_txt(w, l, ti)})", sport)
        else:
            audit.add("extra_games", "low", key,
                      f"{key}: we have {gp} games ({rec_txt(w, l, ti)}), MSHSAA has {ms_gp} ({rec_txt(*ms)})",
                      sport, min_age_days=grace)


def check_games(audit, sport, scfg, games, rated_names):
    today = audit.today
    by_matchup = collections.defaultdict(list)
    by_team_day = collections.defaultdict(list)
    miss_days = audit.cfg.get("missing_result_days", 3)
    lo, hi = scfg.get("min_score", 0), scfg.get("max_score")
    # Missing results only matter while a sport is live or just wrapped up (3 weeks).
    live_or_recent = True
    if scfg.get("live"):
        start, end = (dt.date.fromisoformat(str(d)) for d in scfg["live"])
        live_or_recent = start <= today <= end + dt.timedelta(days=21)
    for g in games:
        t1, t2, d = g.get("team1"), g.get("team2"), g.get("date")
        if not t1 or not t2:
            audit.add("blank_team", "medium", f"{d}:{t1}:{t2}", game_label(g), sport)
            continue
        if norm(t1) == norm(t2):
            audit.add("self_game", "medium", f"{d}:{t1}", game_label(g), sport)
            continue
        by_matchup[(d, frozenset((t1, t2)))].append(g)
        by_team_day[(t1, d)].append(g)
        by_team_day[(t2, d)].append(g)
        try:
            gdate = dt.date.fromisoformat(d)
        except (TypeError, ValueError):
            audit.add("impossible_score", "medium", f"date:{t1}:{t2}:{d}", f"Bad date: {game_label(g)}", sport)
            continue
        if scored(g):
            if gdate > today:
                audit.add("future_score", "high", f"{d}:{t1}:{t2}", game_label(g), sport)
            if not g.get("forfeit"):
                s1, s2 = g["score1"], g["score2"]
                bad = min(s1, s2) < 0 or (hi is not None and max(s1, s2) > hi) or (lo and min(s1, s2) < lo)
                if bad:
                    audit.add("impossible_score", "medium", f"{d}:{t1}:{t2}", game_label(g), sport)
                if s1 == s2 and not scfg.get("ties", True):
                    audit.add("tie_not_allowed", "high", f"{d}:{t1}:{t2}", game_label(g), sport)
        elif live_or_recent and (today - gdate).days >= miss_days:
            audit.add("missing_result", "low", f"{d}:{t1}:{t2}", game_label(g), sport)
        for side in ("1", "2"):
            if g.get(f"team{side}_classified") and g.get(f"team{side}") not in rated_names:
                audit.add("unrated_team", "medium", g[f"team{side}"],
                          f"{g[f'team{side}']} (classified in the games file, e.g. {d}) has no rating", sport)

    for (d, pair), gs in by_matchup.items():
        if len(gs) < 2:
            continue
        names = " vs ".join(sorted(pair))
        # Compare scores from one fixed team's point of view.
        anchor = sorted(pair)[0]
        views = {(g["score1"], g["score2"]) if g["team1"] == anchor else (g["score2"], g["score1"])
                 for g in gs if scored(g)}
        if len(views) > 1:
            txt = ", ".join(f"{a}-{b}" for a, b in sorted(views))
            audit.add("conflicting_scores", "high", f"{d}:{names}", f"{d} {names}: listed as {txt} ({anchor}'s score first)", sport)
        else:
            audit.add("duplicate_game", "medium", f"{d}:{names}", f"{d} {names}: listed {len(gs)} times", sport)

    if scfg.get("one_game_per_day"):
        for (team, d), gs in by_team_day.items():
            opps = {g["team2"] if g["team1"] == team else g["team1"] for g in gs}
            if len(opps) > 1:
                audit.add("two_games_one_day", "medium", f"{d}:{team}",
                          f"{team} on {d}: vs " + ", ".join(sorted(opps)), sport)


def check_schedule(audit, sport, scfg, games, schedule):
    teams = (schedule or {}).get("teams") or {}
    if not isinstance(teams, dict):
        return
    from_games = collections.defaultdict(collections.Counter)
    for g in games:
        if not scored(g):
            continue
        from_games[g["team1"]][(g["date"], g["team2"], g["score1"], g["score2"])] += 1
        from_games[g["team2"]][(g["date"], g["team1"], g["score2"], g["score1"])] += 1
    for team, rows in teams.items():
        sched = collections.Counter(
            (r.get("date"), r.get("opponent"), r.get("team_score"), r.get("opp_score"))
            for r in rows if r.get("team_score") is not None and r.get("opp_score") is not None)
        want = from_games.get(team, collections.Counter())
        if sched == want:
            continue
        only_sched = sched - want
        only_games = want - sched
        parts = []
        if only_sched:
            parts.append("schedule only: " + "; ".join(f"{d} vs {o} {a}-{b}" for d, o, a, b in sorted(only_sched)[:3]))
        if only_games:
            parts.append("games file only: " + "; ".join(f"{d} vs {o} {a}-{b}" for d, o, a, b in sorted(only_games)[:3]))
        audit.add("schedule_mismatch", "high", team, f"{team}: " + " | ".join(parts), sport)

    for copy in scfg.get("copies") or []:
        data, err = load_local(copy)
        if err:
            audit.add("feed_error", "high", copy, f"{copy}: {err}", sport)
            continue
        a, b = data.get("teams") or {}, teams
        differ = sorted(t for t in set(a) | set(b) if a.get(t) != b.get(t))
        if differ:
            audit.add("copy_out_of_sync", "medium", copy,
                      f"{copy} differs from the live schedule for {len(differ)} teams "
                      f"(e.g. {', '.join(differ[:3])}); generated {data.get('generated')} vs {schedule.get('generated')}",
                      sport)


def check_ratings(audit, sport, scfg, teams, slug_by_name):
    if scfg.get("ovr_is_off_plus_def"):
        for t in teams:
            if None in (t.get("off_rating"), t.get("def_rating"), t.get("ovr_rating")):
                continue
            if abs(t["off_rating"] + t["def_rating"] - t["ovr_rating"]) > 0.05:
                audit.add("ovr_math", "medium", t["school"],
                          f"{t['school']}: OFF {t['off_rating']} + DEF {t['def_rating']} != OVR {t['ovr_rating']}", sport)
    ranks = collections.Counter(t.get("ovr_rank") for t in teams)
    dups = sorted(r for r, n in ranks.items() if n > 1 and r is not None)
    if dups:
        audit.add("rank_order", "medium", "dup", f"Duplicate OVR ranks: {dups[:10]}", sport)
    srt = sorted((t for t in teams if t.get("ovr_rating") is not None), key=lambda t: -t["ovr_rating"])
    for a, b in zip(srt, srt[1:]):
        if a["ovr_rating"] > b["ovr_rating"] and (a.get("ovr_rank") or 0) > (b.get("ovr_rank") or 0):
            audit.add("rank_order", "medium", f"{a['school']}>{b['school']}",
                      f"{a['school']} (OVR {a['ovr_rating']}, #{a['ovr_rank']}) is ranked below "
                      f"{b['school']} (OVR {b['ovr_rating']}, #{b['ovr_rank']})", sport)

    classes, err = load_official_classes(scfg)
    if err:
        audit.add("feed_error", "high", "classes", err, sport)
    for t in teams:
        name = t["school"]
        if slug_for(name, slug_by_name) is None:
            audit.add("no_slug", "high", name, f"{name}: no matching school (rankings link will break)", sport)
        if not classes or norm(name) not in classes:
            continue
        want_c, want_d = classes[norm(name)]
        diffs = []
        if want_c is not None and t.get("classification") is not None and str(want_c) != str(t["classification"]):
            diffs.append(f"Class {t['classification']} in ratings vs Class {want_c} official")
        if want_d is not None and t.get("district") is not None and str(want_d) != str(t["district"]):
            diffs.append(f"District {t['district']} in ratings vs District {want_d} official")
        if diffs:
            audit.add("class_mismatch", "high", name, f"{name}: " + "; ".join(diffs), sport)


def check_freshness(audit, sport, scfg, ratings, schedule, games):
    """Stale = not rebuilt in stale_hours AND games were scheduled since the last rebuild
    (so idle stretches like the week before a state final don't count)."""
    if not is_live(scfg, audit.today):
        return
    limit = audit.cfg.get("stale_hours", 30)
    tz = audit.cfg.get("timezone", "America/Chicago")
    sched_label = scfg.get("schedule_local") or f"{scfg['repo']}/{scfg['schedule']}"
    stamps = [
        (sched_label, parse_time((schedule or {}).get("generated"), "UTC")),
        (f"{scfg['repo']}/{scfg['ratings']}", parse_time((ratings or {}).get("last_updated"), "UTC")),
    ]
    rec, _ = load_local(scfg["season_records"])
    stamps.append((scfg["season_records"], parse_time((rec or {}).get("scraped_at"), tz)))
    game_dates = sorted({g.get("date") for g in games or [] if g.get("date")})
    for label, t in stamps:
        if t is None:
            continue
        age = (audit.now - t).total_seconds() / 3600
        since = t.astimezone(ZoneInfo(tz)).date().isoformat()
        missed = [d for d in game_dates if since <= d < audit.today.isoformat()]
        if age > limit and missed:
            audit.add("stale", "high", label,
                      f"{label}: last rebuilt {age:.0f} hours ago ({t.astimezone(ZoneInfo(tz)):%b %d %I:%M %p}); "
                      f"games since then on {len(missed)} day{'s' if len(missed) != 1 else ''}", sport)


def check_daily_outputs(audit):
    limit = audit.cfg.get("stale_hours", 30)
    tz = audit.cfg.get("timezone", "America/Chicago")
    for item in audit.cfg.get("daily_outputs") or []:
        data, err = load_local(item["file"])
        if err:
            audit.add("feed_error", "high", item["file"], f"{item['name']} ({item['file']}): {err}")
            continue
        t = parse_time(data.get(item.get("field", "generated")), item.get("tz", tz))
        if t and (audit.now - t).total_seconds() / 3600 > limit:
            age = (audit.now - t).total_seconds() / 3600
            audit.add("stale", "high", item["file"], f"{item['name']} ({item['file']}): last built {age:.0f} hours ago")


def check_dead_urls(audit):
    pattern = re.compile(r"https://raw\.githubusercontent\.com/[^\s\"'()<>]+")
    files = (glob.glob(os.path.join(ROOT, "*.py")) + glob.glob(os.path.join(ROOT, "scripts", "*.py"))
             + glob.glob(os.path.join(ROOT, "*.yaml")) + glob.glob(os.path.join(ROOT, ".github", "workflows", "*.yml")))
    where = collections.defaultdict(set)
    for path in files:
        try:
            text = open(path, encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        for url in pattern.findall(text):
            url = url.rstrip(".,;:`")
            if "{" in url or url.endswith("/"):
                continue  # templates and folder bases
            where[url].add(os.path.relpath(path, ROOT))
    for url, used_in in sorted(where.items()):
        req = urllib.request.Request(url, method="HEAD")
        try:
            urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                audit.add("dead_url", "medium", url,
                          f"{url.split('githubusercontent.com/')[1]} (used in {', '.join(sorted(used_in))})")
        except Exception:  # noqa: BLE001 - network blips aren't data problems
            pass


# ----------------------------------------------------------------------------- run

def run_audit(cfg, today, now, skip_urls=False):
    audit = Audit(cfg, today, now)
    slug_by_name = build_school_lookups()
    for sport, scfg in (cfg.get("sports") or {}).items():
        ratings, err = load_sport_file(scfg["repo"], scfg["ratings"])
        if err:
            audit.add("feed_error", "high", scfg["ratings"], f"{scfg['repo']}/{scfg['ratings']}: {err}", sport)
            ratings = None
        games, err = load_sport_file(scfg["repo"], scfg["games"])
        if err:
            audit.add("feed_error", "high", scfg["games"], f"{scfg['repo']}/{scfg['games']}: {err}", sport)
            games = None
        if scfg.get("schedule_local"):
            schedule, err = load_local(scfg["schedule_local"])
            where = scfg["schedule_local"]
        else:
            schedule, err = load_sport_file(scfg["repo"], scfg["schedule"])
            where = f"{scfg['repo']}/{scfg['schedule']}"
        if err:
            audit.add("feed_error", "high", where, f"{where}: {err}", sport)
            schedule = None
        if isinstance(games, dict):
            games = games.get("games", [])
        teams = (ratings or {}).get("teams") or []

        check_freshness(audit, sport, scfg, ratings, schedule, games)
        if games is not None:
            check_records(audit, sport, scfg, games)
            check_games(audit, sport, scfg, games, {t["school"] for t in teams} if teams else set(
                g["team1"] for g in games) | set(g["team2"] for g in games))
            if schedule is not None:
                check_schedule(audit, sport, scfg, games, schedule)
        if teams:
            check_ratings(audit, sport, scfg, teams, slug_by_name)
    check_daily_outputs(audit)
    if not skip_urls:
        check_dead_urls(audit)

    ignore = cfg.get("ignore") or []
    return {k: v for k, v in audit.issues.items() if not any(k.startswith(p) for p in ignore)}


def merge_state(issues, prev, now_iso, today, baseline=False):
    """Track first-seen dates; decide which issues are visible and which are new.
    baseline=True marks everything open today as already known (first run)."""
    prev_issues = prev.get("issues", {})
    state = {}
    for key, it in issues.items():
        p = prev_issues.get(key, {})
        first = p.get("first_seen", today.isoformat())
        age = (today - dt.date.fromisoformat(first)).days
        visible = baseline or p.get("visible") or age >= it["min_age_days"]
        it.update(first_seen=first, age_days=age, visible=visible,
                  new=visible and not p.get("visible") and not baseline)
        state[key] = {"first_seen": first, "last_seen": today.isoformat(), "visible": visible,
                      "check": it["check"], "sport": it["sport"], "text": it["text"]}
    resolved = [dict(v, key=k) for k, v in prev_issues.items() if k not in issues and v.get("visible")]
    return state, resolved


def sport_label(cfg, sport):
    if not sport:
        return "Site-wide"
    return (cfg.get("sports", {}).get(sport) or {}).get("label", sport)


def build_report(cfg, issues, resolved, today):
    vis = [dict(v, key=k) for k, v in issues.items() if v["visible"]]
    new = [i for i in vis if i["new"]]
    old = [i for i in vis if not i["new"]]
    n_examples = cfg.get("max_examples", 12)
    brand = cfg.get("brand", "All MO Sports")

    def group(items):
        # Most serious first; within a severity, sports in season before finished ones.
        g = collections.defaultdict(list)
        for i in items:
            scfg = (cfg.get("sports") or {}).get(i["sport"]) or {}
            live = 0 if (not i["sport"] or is_live(scfg, today)) else 1
            g[(SEVERITY_ORDER[i["severity"]], live, i["check"], i["sport"] or "")].append(i)
        return sorted(g.items())

    if new:
        subject = f"{brand} audit: {len(new)} new issue{'s' if len(new) != 1 else ''} ({len(vis)} open)"
    else:
        subject = f"{brand} audit: all clear ({len(vis)} known issue{'s' if len(vis) != 1 else ''} open)"

    md = [f"# {brand} data audit - {today:%A, %B %d, %Y}", ""]
    h = [f"<h2 style='margin:0 0 4px'>{html.escape(brand)} data audit</h2>",
         f"<div style='color:#666;margin-bottom:16px'>{today:%A, %B %d, %Y}</div>"]
    summary = (f"{len(new)} new, {len(old)} still open, {len(resolved)} fixed since last run.")
    md += [summary, ""]
    h.append(f"<p><b>{summary}</b></p>")

    def section(title, items, full):
        if not items:
            return
        md.extend([f"## {title}", ""])
        h.append(f"<h3 style='border-bottom:2px solid #0b2a55;padding-bottom:4px'>{html.escape(title)}</h3>")
        for (sev, _live, check, sport), rows in group(items):
            name, explain = CHECKS.get(check, (check, ""))
            sev_name = SEVERITY_LABEL[rows[0]["severity"]]
            head = f"{sport_label(cfg, sport)}: {name} ({len(rows)})"
            md.append(f"### [{sev_name}] {head}")
            color = {"high": "#b00020", "medium": "#b26a00", "low": "#555"}[rows[0]["severity"]]
            h.append(f"<p style='margin:12px 0 2px'><span style='color:{color};font-weight:bold'>{sev_name}</span> "
                     f"&middot; <b>{html.escape(head)}</b><br><span style='color:#666;font-size:13px'>{html.escape(explain)}</span></p>")
            if full:
                shown = sorted(rows, key=lambda r: r["text"])[:n_examples]
                md.extend(f"- {r['text']}" for r in shown)
                h.append("<ul style='margin:4px 0;font-size:13px'>" +
                         "".join(f"<li>{html.escape(r['text'])}</li>" for r in shown) + "</ul>")
                if len(rows) > len(shown):
                    md.append(f"- ...and {len(rows) - len(shown)} more (see output/audit/issues_latest.json)")
                    h.append(f"<div style='font-size:13px;color:#666'>...and {len(rows) - len(shown)} more in output/audit/issues_latest.json</div>")
            else:
                oldest = max(r["age_days"] for r in rows)
                md.append(f"- open; oldest {oldest} day{'s' if oldest != 1 else ''}")
                h.append(f"<div style='font-size:13px;color:#666'>oldest {oldest} day{'s' if oldest != 1 else ''}</div>")
            md.append("")

    section("New since last run", new, True)
    section("Still open", old, False)
    if resolved:
        md.extend(["## Fixed since last run", ""] + [f"- {sport_label(cfg, r.get('sport'))}: {r['text']}" for r in resolved[:n_examples]] + [""])
        h.append("<h3 style='border-bottom:2px solid #0b2a55;padding-bottom:4px'>Fixed since last run</h3><ul style='font-size:13px'>"
                 + "".join(f"<li>{html.escape(sport_label(cfg, r.get('sport')))}: {html.escape(r['text'])}</li>" for r in resolved[:n_examples])
                 + "</ul>")
    if not vis and not resolved:
        md.append("No problems found.")
        h.append("<p>No problems found.</p>")
    body_html = "<div style='font-family:Arial,sans-serif;max-width:760px'>" + "".join(h) + "</div>"
    return subject, "\n".join(md), body_html, new


def send_email(cfg, subject, text, body_html):
    import smtplib
    from email.message import EmailMessage
    user = os.environ.get("GMAIL_USER")
    pw = os.environ.get("GMAIL_APP_PASSWORD")
    to = os.environ.get("REPORT_TO") or cfg.get("report_to") or user
    if not (user and pw):
        print("(email not sent: GMAIL_USER / GMAIL_APP_PASSWORD not set)")
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.set_content(text)
    msg.add_alternative(body_html, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login(user, pw)
        smtp.send_message(msg)
    print(f"Emailed {to}: {subject}")
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(ROOT, "audit_config.yaml"))
    ap.add_argument("--email", action="store_true", help="email the report")
    ap.add_argument("--dry-run", action="store_true", help="don't update output/audit/audit_state.json")
    ap.add_argument("--skip-url-check", action="store_true", help="skip the dead-link scan")
    ap.add_argument("--baseline", action="store_true",
                    help="first run: record everything open today as known, so emails only show new problems")
    ap.add_argument("--today", help="pretend today is YYYY-MM-DD (testing)")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    tz = ZoneInfo(cfg.get("timezone", "America/Chicago"))
    now = dt.datetime.now(tz)
    today = dt.date.fromisoformat(args.today) if args.today else now.date()

    issues = run_audit(cfg, today, now, skip_urls=args.skip_url_check)

    prev = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            prev = json.load(f)
    state, resolved = merge_state(issues, prev, now.isoformat(), today, baseline=args.baseline)
    subject, text, body_html, new = build_report(cfg, issues, resolved, today)

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "latest_report.md"), "w", encoding="utf-8") as f:
        f.write(text + "\n")
    with open(os.path.join(OUT_DIR, "issues_latest.json"), "w", encoding="utf-8") as f:
        json.dump({"generated": now.isoformat(timespec="seconds"),
                   "issues": [dict(v, key=k) for k, v in sorted(issues.items())]}, f, indent=1)
    if not args.dry_run:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"last_run": now.isoformat(timespec="seconds"), "issues": state}, f, indent=1, sort_keys=True)

    print(subject)
    counts = collections.Counter(v["check"] for v in issues.values() if v["visible"])
    for check, n in counts.most_common():
        print(f"  {n:5d}  {check}")

    if args.email and (new or resolved or cfg.get("email_when_clean", True)):
        send_email(cfg, subject, text, body_html)


if __name__ == "__main__":
    sys.exit(main())

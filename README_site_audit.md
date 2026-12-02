# Daily Data Audit
 
Every morning `scripts/Site_Audit.py` checks the data behind allmosports.com for mistakes and
contradictions and emails a report to allmosports63775@gmail.com. Settings are in `audit_config.yaml`.
 
## Files
 
| File | What it is |
|---|---|
| `scripts/Site_Audit.py` | The audit |
| `audit_config.yaml` | Sports, file names, season dates, thresholds, issues to ignore |
| `.github/workflows/site-audit.yml` | Runs the audit and commits `output/audit/` |
| `output/audit/latest_report.md` | Today's report (same as the email) |
| `output/audit/issues_latest.json` | Every open issue, with no example limit |
| `output/audit/audit_state.json` | When each issue was first seen (how the audit knows what's new) |
 
## Setup (one time)
 
1. Commit the three files above to `All_MO_Sports-Data`.
2. The workflow reuses the `GMAIL_USER` and `GMAIL_APP_PASSWORD` secrets Scorigami already uses.
3. In cron-job.org, add a job like the Scorigami one: POST to
   `https://api.github.com/repos/AllMOSports/All_MO_Sports-Data/actions/workflows/site-audit.yml/dispatches`
   with body `{"ref":"main"}`, daily at **6:30 AM Central** (after the nightly ratings runs, the
   MSHSAA records scrape, the Cup and the homepage build).
4. First run: start it from the Actions tab. Leave `baseline` false to get the full list once;
   set it true if you'd rather only hear about problems that show up from today on.
## What's checked
 
- **Records vs MSHSAA**: each team's W-L-T and points for/against from our games file vs MSHSAA's
  Season Records page. Same number of games but different numbers means a score is wrong on one
  side. Gaps in game counts are listed separately. "We have more games than MSHSAA" waits
  `extra_games_grace_days` before it's reported, since MSHSAA usually just hasn't caught up.
- **Games**: duplicates, the same game with two different scores, blank team names, scores outside
  `min_score`/`max_score`, ties in sports without ties, two games in one day (football), scores on
  future dates, and past games still missing a score.
- **Schedule vs games**: every team's schedule file matches the games file exactly.
- **Ratings**: OVR = OFF + DEF, ranks follow ratings, no shared ranks, every team resolves to a
  school page (same co-op/alias matching as the site's builders), and class/district match the
  season's official class list.
- **Freshness**: a live sport's ratings, schedule or MSHSAA records not rebuilt in `stale_hours`
  while games were played; same for the homepage and Cup outputs.
- **Dead links**: raw.githubusercontent.com URLs in this repo's scripts and configs that return 404.
## Maintenance
 
- **New season / new sport**: add or update its block under `sports:` in `audit_config.yaml`
  (repo, file names, `live` dates). Spring sports go in once their 2027 repos exist.
- **Silence a known, accepted issue**: copy its `key` from `issues_latest.json` into `ignore:`.
  A key prefix silences a whole group, for example `extra_games:girls_volleyball:`.
- **Run it locally**: `python scripts/Site_Audit.py --dry-run`. Add `--today 2026-12-10` to test
  dates. Set `AUDIT_LOCAL_ROOT` to a folder of sport-repo clones to read them from disk.
 

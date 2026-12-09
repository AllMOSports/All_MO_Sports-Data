# State Tournament (Postseason) Database

Page with every MSHSAA state champion, runner-up and Final Four team in all 9 sports (as far back as 1926 for boys basketball), plus the quarterfinal, semifinal, 3rd place and title games since 2010 (football) and 2012 (the other fall and winter sports).

## Files

| File | Goes in `All_MO_Sports-Data` at | What it does |
|---|---|---|
| `Build_Postseason_Database.py` | `scripts/` | Builds the data file |
| `build-postseason-database.yml` | `.github/workflows/` | Runs the build and commits the output |
| `postseason_additions.json` | `data/` | Placements you add by hand, such as 2026 fall champions |
| `postseason_database.json` | `output/postseason/` | The data the page reads (the workflow rebuilds it) |
| `postseason_build_report.json` | `output/postseason/` | Every class-season the build couldn't fully match, and why |
| `postseason-database-snippet.html` | WPCode (and `snippets/` if you want a copy) | The page |

## Setup

1. Upload the files above to the repo at those paths.
2. In GitHub, go to **Actions**, open **Build Postseason Database**, and click **Run workflow**. It also runs on its own whenever `state_tournament_history.json`, `postseason_additions.json`, a season schedule, or the script changes, and once a week as a backup.
3. In WordPress, go to **WPCode**, choose **Add Snippet**, then **HTML Snippet**. Paste `postseason-database-snippet.html` and save.
4. Make a new page (suggested URL `/state-tournament-database/`), add the snippet's shortcode, and publish.

You don't need a cron-job.org trigger. If you want one anyway, send a `repository_dispatch` with `event_type: build-postseason-database`.

## Deep links

- `?school=rockhurst` opens a school's profile
- `?view=titles|schools|streaks|year|games|records|h2h` opens a tab
- `?psport=girls_volleyball` preselects a sport
- `?sy=2025-26` opens a school year

You could link these from Sport Detail (`?school={slug}`) and from School Reports.

## How the games are rebuilt

The schedules don't label rounds, so the script works backward from each class's Final Four in the history file:

- **Title game:** the champion's win over the runner-up
- **3rd place game:** the 3rd place team's win over the 4th place team
- **Semifinals:** the champion's and runner-up's wins over the other Final Four teams
- **Quarterfinals:** each Final Four team's last win before its semifinal

Each step has to fall within 14 days of the next round. Anything that fails a check is left out instead of guessed, and is listed in `postseason_build_report.json`.

## Current gaps (from the first build)

- **Girls Volleyball 2012-2019:** the schedules are missing the state semifinal games, so only the title and 3rd place games show for those years. 2020 onward is complete.
- **Fall Softball 2025:** `output/fall_softball_schedule_2025.json` stops around Oct 25 and has almost no November games, so the 2025 state rounds are missing.
- **2026 fall seasons** (football, volleyball, boys soccer, fall softball) aren't in `state_tournament_history.json` yet. Add the Final Four finishes to `data/postseason_additions.json`, or rebuild the history file.
- **Baseball, Girls Soccer, Spring Softball:** placements only, until the historical schedules are backfilled. Then add each to `GAME_SPORTS` in the script.
- 9 other class-seasons (out of 426) are partly matched. Four are 2019-20 basketball classes whose Final Fours were never played (COVID), so the script finds no semifinals. The rest are single games missing from the schedules (e.g. Football 2014 Class 6, Football 2025 Class 2). See the build report.

## Notes

- Ranks shown on games (`#12 · C#3`) are each team's **final** statewide and class OVR rank that season, so they include the postseason. "Upset" means the winner's final rank was 10 or more spots lower than the loser's.
- Co-op names are credited to the host school (e.g. "Jefferson (Conception) with South Nodaway" counts as Jefferson (Conception)). Old spellings that didn't match are mapped in `EXTRA_ALIASES` at the top of the script. Add to it if you spot a school split into two rows.
- Schools that closed or merged (e.g. Country Day St. Louis) keep their own name and aren't combined with today's school.
- The snippet has no double-ampersand operators and no literal ampersands, so WordPress won't mangle it.

# UFCC — Unofficial Football Club Championship

A single imaginary title that passes to whichever club beats the current
holder, every single match, since **11 November 1871** (Upton Park 0–3
Clapham Rovers — Clapham Rovers became the first champion).

Live: <https://ufcc-stats.github.io/UFCC/>

## What you can do on the site

- **Feed** — every title match in reverse chronological order, with a draggable
  year timeline. The hero on top shows the current champion, how long they've
  held it, and their next scheduled match.
- **Rankings** — clubs sorted by matches defended.
- **Longest reigns** — top 100 individual reigns.
- **Countries** — clubs grouped by country.
- **Map** — every champion on a world map, sized by total days held.
- **Stats** — totals, current champion, longest/shortest reign, busiest year.
- **Search** — across every match in history.

## Where the data comes from

The historical lineage was scraped once from
[stevesfootballstats.uk](https://www.stevesfootballstats.uk/unofficial_football_club_championship_ufcc.html).
Daily updates combine [football-data.org](https://www.football-data.org/)
with ESPN's public all-competitions club schedule. The free football-data
plan excludes competitions such as the Coupe de France and FIFA Intercontinental
Cup. ESPN is queried before applying the title transfers, not just when
football-data returns zero matches; the feeds are merged chronologically,
deduplicated and checked for conflicting results and opposing-club identities.
Only orthographic and explicit FC/CF/AFC name variants are normalized; ambiguous
club names, multiple distinct matches on the anchor date, or conflicting
results halt the update. Friendlies are excluded.
Verified ESPN team IDs are stored in `data/espn_team_map.json` and new
opponent IDs are learned from overlapping matches.

If ESPN is unavailable or cannot confirm the last stored match, the original
UFCC history provides a fallback anchored to that exact match and a continuous
tail. This fallback also checks every overlapping primary result and blocks
unconfirmed gaps (except later matches of a former holder after a confirmed
title transfer). An ESPN anchor conflict is not treated as an outage.
If neither source can establish the chain, the update fails rather than
advancing the champion over an unknown match. ESPN's endpoint is public and
not a guaranteed API contract; future coverage may need additional mappings.
The next fixture is selected from both schedules, including cups.

A GitHub Actions workflow runs the updater and exports the site automatically.
Scheduled GitHub runs can be delayed; the site is not a guaranteed live score
service. On 31 December 2026 the missing 16 December (2–0 against Mamelodi
Sundowns) and 19 December (0–6 at Saint-Pierre Milizac) results were verified
against the PSG official match reports and restored. Tests: `python -m unittest
-v test_club_schedule test_ufwc`.

## A couple of design choices

- **Matches, not days, is the primary ranking metric.** Days on the calendar
  are misleading — a club crowned in May and beaten in the first August
  matchday looks dominant but barely defended the title. Days are still shown
  as secondary info.
- **World War years are excluded from day counts** (1914–1919 and 1939–1946),
  when European league football was suspended.

## Two modes: clubs (UFCC) and nations (UFWC)

The top bar has a **Clubs / Nations** toggle. "Nations" switches the whole
site to the **UFWC — Unofficial Football World Championships**: the same
boxing-style title, but contested by national teams since the first ever
international (Scotland 0–0 England, 1872). It uses a distinct emerald theme,
flag emoji instead of crests, and groups the "Countries" view by confederation.

The nations dataset is rebuilt from [theufwc.com](https://www.theufwc.com)'s API
on every run of `scrape_ufwc.py`. When that site lags behind (typically during a
tournament), `ufwc_live.py` follows the current champion via
[football-data.org](https://www.football-data.org/) and appends the missing
title matches, applying the same boxing-style rule; once theufwc.com catches up,
the full rebuild absorbs them with no duplicates. Wikipedia supplies title
changes and defences outside the API's coverage, even without an API key.
The complete extended lineage is saved in `data/ufwc_base.json` after each
successful rebuild. An outdated API cannot discard this saved tail, and a
Wikipedia title change against a team other than the saved champion stops
publication instead of silently skipping a reign. A GitHub Action keeps it
in sync automatically and runs `python -m unittest -v test_ufwc` first.

When the primary UFWC API returns HTTP 401 or is otherwise unavailable, the
dataset retains the saved lineage and emits a GitHub Actions warning; Nations
`stats.json` identifies this with `history_source: "saved_snapshot"` and
`history_warning`. A successful job then means the saved history was preserved,
not that the primary API confirmed fresh results. For mapped senior nations (Belgium, Germany, Italy, France and Türkiye),
the public ESPN all-competitions schedule supplies the next fixture, including
the Nations League, and supplement results only after matching the last
recorded title match by date, participants and actual score. On title transfer
it follows the mapped successor; conflicts, unknown scores or competitions
leave the existing lineage intact and set `results_verification: "espn_unconfirmed"`.
An independently matched anchor and inspected schedule is indicated by
`results_verification: "espn_anchor_matched"`, not a guarantee of upstream
coverage. For unmapped nations the
existing football-data.org, Wikipedia and UFWC sources still apply. A
previously published future fixture is retained during a source failure only
if it belongs to the current champion, and marked `verification: "cached"`.
The 25 March 2027 Belgium–Germany fixture is independently confirmed by
[UEFA](https://www.uefa.com/uefanationsleague/match/2050901--belgium-vs-germany/)
and the [Belgian FA](https://tickets.rbfa.be/en/event/info/Belgium-Germany/e1ba24fb-91ca-4472-8b44-cc7b0ef23b9c).

## Repo

```
docs/                 GitHub Pages root (static site)
docs/data/            clubs (UFCC) JSON
docs/data-ufwc/       nations (UFWC) JSON
ufcc.db               SQLite database (clubs)
update_from_api.py    incremental updater (football-data.org + all-competition ESPN)
club_schedule.py      supplemental results, fixtures and original lineage fallback
export_web.py         SQLite → JSON exporter (clubs)
scrape_ufwc.py        UFWC nations scraper (theufwc.com) → docs/data-ufwc/
ufwc_live.py          live tail: follows the champion via football-data.org
scrape_*.py           one-shot historical scrapers (clubs)
.github/workflows/    automation
```

# Toggl Insights

[![CI](https://github.com/mbologna/toggl-insights/actions/workflows/ci.yml/badge.svg)](https://github.com/mbologna/toggl-insights/actions/workflows/ci.yml)
[![coverage gate](https://img.shields.io/badge/coverage%20gate-%E2%89%A594%25-brightgreen)](pyproject.toml)
[![release](https://img.shields.io/github/v/release/mbologna/toggl-insights?sort=semver)](https://github.com/mbologna/toggl-insights/releases)
[![Python](https://img.shields.io/badge/python-%E2%89%A53.15-blue?logo=python&logoColor=white)](pyproject.toml)
[![image](https://img.shields.io/badge/image-ghcr.io%2Fmbologna%2Ftoggl--insights-blue?logo=docker&logoColor=white)](https://github.com/mbologna/toggl-insights/pkgs/container/toggl-insights)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://www.mypy-lang.org/static/mypy_badge.svg)](https://mypy-lang.org/)
[![security: bandit](https://img.shields.io/badge/security-bandit-yellow.svg)](https://github.com/PyCQA/bandit)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://github.com/pre-commit/pre-commit)
[![Renovate](https://img.shields.io/badge/renovate-enabled-brightgreen?logo=renovatebot)](https://docs.renovatebot.com/)
[![Conventional Commits](https://img.shields.io/badge/Conventional%20Commits-1.0.0-%23FE5196?logo=conventionalcommits&logoColor=white)](https://www.conventionalcommits.org/)
[![Copier](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/copier-org/copier/master/img/badge/badge-grayscale-inverted-border-orange.json)](https://github.com/mbologna/python-app-template)

A time-tracking dashboard and alerts for [Toggl Track](https://track.toggl.com),
built on its Reports API. Toggl's APIs return only recent history on demand, so
the app keeps its own SQLite archive of every time entry. One
FastAPI app serves a single-page dashboard: daily, weekly, monthly and yearly
charts, year-over-year comparison, hours per tag, a GitHub-style activity
heatmap, hour-of-day patterns, weekly targets and annual goals. Scheduled entrypoints send weekly and
monthly reports, and a nudge when a habit lapses, through [Apprise](https://github.com/caronc/apprise).

![The Patterns tab: hours per weekday by project, and a time-of-day heatmap](docs/screenshot.png)

*Generated, fictional data (`scripts/demo.py`).*

## Architecture

```
                 ┌───────────────────────────────┐
                 │   Toggl Reports API (v3)      │
                 └───────────────┬───────────────┘
                                 │
                 ┌───────────────▼───────────────┐
                 │   TogglReportsClient          │  toggl.py
                 │   (rate-limit aware, chunks   │
                 │    ranges into ≤366d pages)   │
                 └───────────────┬───────────────┘
                                 │
                 ┌───────────────▼───────────────┐
                 │   TogglArchive (SQLite)       │  one row per time entry,
                 │   /data/toggl.db              │  kept in line with Toggl
                 └───┬───────────────────────┬───┘
                     │                       │
   ┌─────────────────▼────────────┐   ┌──────▼───────────────────────┐
   │  FastAPI app (main.py)       │   │  Alert entrypoints           │
   │  - background sync thread    │   │  (alerts.py, run via         │
   │    (hourly 90-day sync +     │   │   toggl-alerts)              │
   │    a daily full-history      │   │  - weekly digest             │
   │    check against Toggl)      │   │  - monthly report            │
   │  - /api/data, /api/heatmap,  │   │  - past-years look back      │
   │    /api/hours, /api/sessions,│   │  - session-gap nudge         │
   │    /api/tags, /api/export    │   └───────────────┬──────────────┘
   │    and /health               │                   │
   │  - serves the dashboard      │                   │
   └──────────────────────────────┘                   │
                                                      │
                                              ┌───────▼───────┐
                                              │    Apprise    │
                                              └───────────────┘
```

The dashboard (`main.py`) and the alert entrypoints (`alerts.py`) are
independent processes sharing the same SQLite archive (same `toggl-insights-data`
PVC in k8s), but only the dashboard's background thread ever calls the Reports
API: hourly, plus the daily full-history check (below). The alert entrypoints
only read the archive, so they are at most an hour behind and spend none of
the workspace's hourly quota, which is small on the free plan. On a 402 the
sync waits for the reset that the `X-Toggl-Quota-Resets-In` header announces.
`toggl-cleanup` is the only part that writes to Toggl (see [Cleanup](#cleanup)).

Each archived entry keeps everything the Reports API returns about it:
project, description, task, billable flag and tags. Entries without a project
are kept too, and reported as "No project". The archive also stores the
workspace's projects (archived ones included), tags and clients, from
`/me/projects`, `/me/tags` and `/me/clients`. They are refreshed by each daily
history check, and within the hour when an entry names a project or tag the
archive doesn't know yet. There's no hardcoded project list to maintain. The
charts and reports list the active projects.

## Environment variables

| Variable | Required | Default | Used by | Purpose |
|---|---|---|---|---|
| `TOGGL_API_TOKEN` | yes (dashboard, cleanup) | — | dashboard, cleanup | Toggl API token (Profile → API Token). The alerts don't call Toggl |
| `TOGGL_WORKSPACE_ID` | yes (dashboard, cleanup) | — | dashboard, cleanup | Numeric Toggl workspace ID |
| `APPRISE_URL` | yes (alerts, scheduled cleanup) | — | alerts, cleanup | Apprise notify endpoint. Several space-separated URLs are tried in order, each retried once, until one delivers |
| `TOGGL_DB_PATH` | no | `/data/toggl.db` | all | SQLite archive path |
| `TOGGL_HISTORY_START_DATE` | no | `2006-01-01` | dashboard | How far back the first full-history check reaches |
| `TOGGL_DAILY_TARGET_HOURS` | no | — | dashboard | Daily hours target shown on the Overview tab |
| `TOGGL_WEEKLY_TARGETS` | no | `{}` | both | JSON map `{"project_id": hours}`, weekly per-project targets |
| `TOGGL_YEARLY_GOALS` | no | `{}` | dashboard | JSON map `{"project_id": hours}`, annual goal tracking |
| `TOGGL_IGNORED_TAGS` | no | `[]` | dashboard, alerts | JSON list of tag names to leave out of the Tags tab and the reports' "By tag" section; shell-style wildcards match whole families, e.g. `["from: *", "to: *"]`. Case is ignored |
| `TOGGL_IGNORED_DESCRIPTIONS` | no | `[]` | all | JSON list of entry descriptions never to treat as recurring (see below) |
| `TREND_ALERT_THRESHOLD` | no | `0.25` | alerts | Fractional change beyond which digest/report figures get a ↑/↓ marker (changes under 5% aren't shown) |
| `TREND_ALERT_THRESHOLDS` | no | `{}` | alerts | JSON map `{"project_id": threshold}`, overrides the default per project |
| `OVER_TARGET_THRESHOLD` | no | `0.5` | alerts | Fraction over `TOGGL_WEEKLY_TARGETS` that gets a ⚠ in the digest |
| `ALERT_COOLDOWN_DAYS` | no | `5` | alerts | Minimum days between repeats of the lapsed-routine (per activity) and stale-archive alerts |
| `ALERT_STALE_HOURS` | no | `6` | alerts | Hours without a complete sync with Toggl after which the alerts say the archive is stale |
| `ALERT_DRY_RUN` | no | — | alerts | Log alerts instead of sending them (cooldowns still update) |
| `ALERT_TIMEZONE` | no | `UTC` | all | What "today" is, and the hour of the daily history check (03:00). Entry days and hours follow the offsets in Toggl's own timestamps, i.e. your Toggl profile's timezone |
| `APPRISE_TIMEOUT` | no | `15` | alerts | Seconds each Apprise POST may wait to connect and for each read; generous for a fallback server behind a VPN link that goes cold between infrequent alert runs |
| `CLEANUP_STUB_RATIO` / `CLEANUP_STUB_MIN_SECS` | no | `0.10` / `60` | cleanup | An entry shorter than this share of its activity's median, or than this many seconds, is a stub |
| `CLEANUP_DAILY_RATIO` / `CLEANUP_DAILY_MIN_DAYS` | no | `0.9` / `8` | cleanup | An activity is once a day (same-day entries get merged) when at least this share of its days, over at least this many days in 12 weeks, have a single entry |
| `CLEANUP_LONG_RATIO` / `CLEANUP_LONG_MIN_SECS` | no | `3` / `7200` | cleanup | An entry longer than both is reported as a forgotten timer |
| `CLEANUP_MAX_WRITES` | no | `12` | cleanup | Toggl writes one `--scheduled` run may make (the free plan allows 30 workspace requests an hour, shared with the sync) |
| `CLEANUP_BACKUP_PATH` | no | `cleanup-backup.jsonl` next to `TOGGL_DB_PATH` | cleanup | Backup log that `--restore` replays |

See `.env.template` for a copy-pasteable starting point.

## Local development

```bash
uv sync
cp .env.template .env   # fill in TOGGL_API_TOKEN / TOGGL_WORKSPACE_ID
uv run python scripts/fetch_chartjs.py   # once: the charts' Chart.js, which the app serves
uv run uvicorn toggl_insights.main:app --reload
```

Dashboard: http://localhost:8000. The first boot fetches the whole history
in a background thread (see `TOGGL_HISTORY_START_DATE`) — on the free tier's
hourly quota this can take a while; `/health` stays green throughout (see
below) and the dashboard serves whatever's already archived.

To try the dashboard without a Toggl account, `uv run python scripts/demo.py`
serves it on http://localhost:8000 from three years of made-up entries (no
network calls, once `scripts/fetch_chartjs.py` has run); that's what the
screenshot above shows.

Run an alert entrypoint manually — these read whatever's already in
`TOGGL_DB_PATH`, so the dashboard needs to have been running (and synced at
least once) against the same DB file first, or the archive will just be empty:

```bash
uv run toggl-alerts --digest       # weekly digest (last completed ISO week)
uv run toggl-alerts --monthly      # monthly report (last completed month)
uv run toggl-alerts --year-ago     # this week in past years
uv run toggl-alerts --session-gap  # lapsed-routine nudge
```

Set `ALERT_DRY_RUN=true` to log what would be sent without actually posting to
Apprise (cooldowns still update, so this doesn't give repeated test runs a
clean slate).

## Recurring activities

Besides whole projects, everything also reports on *recurring activities*:
time entry descriptions (across all projects) that repeat week after week,
detected automatically — no list to maintain. A description is recurring when
it shows up in at least half the ISO weeks of a window:

- **last 8 weeks** — the current routine. The lapsed-routine nudge only
  watches these, so a habit you've really dropped stops nudging after about a
  month.
- **last 26 weeks** — reports (digest, monthly report, dashboard) also include
  these, so a routine that recently lapsed keeps showing up as declining.

One-off entries (a documentary, a meeting) never qualify. Exclude anything you don't
want reported or nudged with `TOGGL_IGNORED_DESCRIPTIONS='["Chores"]'`.

`/api/sessions` returns count and avg/median/min/max length for the last 4 and
12 weeks and all time, plus a per-ISO-week series for the last 26 weeks, for
each one — shown in the "Recurring" card on the dashboard's Patterns tab.

`/api/sessions/typical?description=yoga&weeks=4` answers "how long does this
usually take?" for one description, for scripts and phone automations that
need a single number. `description` matches the title ignoring case, emoji
and punctuation, so `?description=morning+yoga` finds "🧘 Morning yoga!", and so
does a part of it like `yoga`. If one title matches exactly, it wins over
titles that only contain the query. Same-day entries are summed into one visit, so a timer
restarted by mistake counts once. With `mode=span` a visit instead runs from the
day's first matching entry to start to its last one to stop, gaps included: for a
stay tracked only at its edges, like gym preparation before and after a workout
whose own entry has another title (`?description=gym+preparation&mode=span`). Today is excluded, because it is usually
still in progress. `minutes` is the median visit over the last `weeks` (1–52,
default 4). The median is used because one short or forgotten-timer day barely
moves it. The response also carries the visit count and the mean, min and max.
The endpoint returns 404 when nothing matches in the window, and 409 with the
candidate list when the substring matches more than one description.

## Tags

The dashboard's Tags tab charts hours per tag by day, week, month or year, and
shows the latest period's split in a donut. `/api/tags` returns the same data:
`tags`, by name, with untagged time last as "No tag" (id 0), and one table per
granularity, shaped like `/api/data`'s project tables. An entry with several
tags counts toward each of them, so a period's tags can add up to more than
its hours.

Tags an automation creates by the dozen, such as one per address a trip starts
from, can be left out with `TOGGL_IGNORED_TAGS='["from: *", "to: *"]'`. They
disappear from the Tags tab and the reports as if the entries didn't carry
them, so an entry left with no other tag counts as "No tag". The archive keeps
them.

## Keeping the archive in line with Toggl

The hourly sync fetches the last 90 days: it adds new entries, updates edited
ones, and marks deleted the ones Toggl no longer returns. That last step only
runs after a complete fetch.

Nothing is ever removed from the archive. An entry deleted in Toggl keeps its
row with a `deleted_at` time; the charts, reports and API leave it out, and
`toggl-cleanup --deleted` lists it. If Toggl returns it again, it is live
again. Toggl has no trash, so this is the only way back from a deletion made
there by mistake (see `--undelete` under [Cleanup](#cleanup)).

Up to a fifth of a window is marked at once. A bigger batch, such as a
deleted project or an API anomaly, waits: each entry is marked only once
complete fetches have missed it for 20 hours. An anomaly rarely lasts that
long; a real deletion always does. So deleting a big project reaches the
archive within about a day. Until then the weekly cleanup message says how
many entries are waiting.

Once a day, from 03:00 local time (`ALERT_TIMEZONE`), the dashboard runs the
same comparison over the whole history, so older edits and deletions reach the
archive too. Its first run starts from `TOGGL_HISTORY_START_DATE`; later ones
start from the archive's earliest entry, about 13 requests for two years of
history. A restart doesn't repeat it on the same day. Every check is recorded,
and the weekly cleanup message reports what the week's checks corrected (or
that none completed).

New columns are added to the archive in place. When a release stores more
about each entry (the archive's schema version goes up), the next history
check starts from `TOGGL_HISTORY_START_DATE` at once, so entries archived
before get the new fields too.

The dashboard shows when the last complete sync finished ("Data as of").

Fetches never follow the Reports API's next-page cursor: it skips entries
(page 2 of a 13-month range started five months after page 1 ended, checked
on 2026-10-25, explicit ordering or not). A range that doesn't fit one
1000-entry page is split in half until each request fits.

## Cleanup

`toggl-cleanup` finds suspicious entries of recurring activities.
Each rule is relative to the activity's own median entry over the last 12
weeks:

- **Stub:** far shorter than usual, such as a timer started by mistake. It
  is deleted.
- **Daily:** more than one entry on a day for an activity that happens once a
  day, such as a timer stopped and restarted. They are merged into the first
  entry, short pieces included. Its new duration is the time the entries
  cover, so gaps are left out and overlaps count once. Once-a-day activities
  are detected automatically: nearly every day they appear on (90%, over at
  least 8 days in 12 weeks) has a single entry. Activities that often repeat
  in a day, such as a drive or a shop, are never merged.
- **Forgotten timer:** far longer than usual. It is only reported, because
  the real stop time is unknown.

```bash
toggl-cleanup                        # report only (the default)
toggl-cleanup --rule stub --apply    # change Toggl and the archive
toggl-cleanup --restore 20261024T210000Z
toggl-cleanup --deleted              # archived entries deleted in Toggl
toggl-cleanup --undelete 4123456789  # re-create them in Toggl from the archive
```

`--since` (default: 90 days ago), `--description` (matched like the API) and `--limit`
narrow a run. Today is never touched, because a timer may still be running.

`--scheduled` is the weekly CronJob. It applies stubs and once-a-day merges
(merges first), at most `CLEANUP_MAX_WRITES` Toggl writes per run, and leaves
the rest for the next run. It only starts a change the remaining hourly quota
can finish, so a merge is never cut off half-way. Then it sends one message
through `APPRISE_URL` listing what it changed, the restore command, and any
forgotten timers from the last 7 days. It sends nothing when there is nothing
to say. Requests are paced to Toggl's one-per-second limit, and a 429 is
retried.

Toggl has no trash, so `--apply` first appends Toggl's own copy of every
entry it changes to the backup log, and only then edits or deletes the entry.
`--restore RUN_ID` replays the log: merged entries get their original
duration back, and deleted ones are re-created with a new id. An entry whose
delete failed (and so is still in Toggl) is skipped, not duplicated. Each change is
one or two API calls, and they count against the same hourly quota as the
sync; on a 402 the run waits for the quota to reset.

`--undelete ID ...` re-creates entries deleted in Toggl, by whatever means,
from the archive's copy: start, duration, description, project, tags, task and
billable flag. Each comes back with a new id. An entry Toggl still has is
skipped, not duplicated.

## Export

`/api/export` returns the whole archive as JSON: every project (archived ones
included), tag and client, and every entry with all its fields.
`?format=csv` gives one row per entry with project and tag names instead (the
dashboard's Export button). `?include_deleted=true` adds the entries deleted
in Toggl, with their `deleted_at`.

## Notifications

Two periodic reports, a look back at past years and one nudge. Changes under 5% are left out; ↑/↓ marks
a change beyond `TREND_ALERT_THRESHOLD` (or the per-project override).

**Weekly digest** (`--digest`, Monday morning) — the last completed ISO week:

```
Week 1–7 Jun
• Fitness: 6.0 h
• Reading: 4.5 h  +12%
• Gardening: 2.0 h  new
Total: 12.5 h  +18% ↑

Recurring:
• Yoga: 3× · avg 1h 15m (usually 2×/wk · 1h 00m)
• Spanish: none (usually 1×/wk)

% vs average of the previous 4 weeks
```

Projects with a `TOGGL_WEEKLY_TARGETS` entry get `· target 5.0 h` with ✓ when
met, or ⚠ when over by more than `OVER_TARGET_THRESHOLD`.

Before the last line, the digest adds the same week a year earlier when
anything was tracked then: hours per project, archived projects included,
and the total.

```
A year ago (23–29 Jun 2025):
• Fitness: 3.0 h
• Old project: 1.5 h
Total: 4.5 h
```

Both reports also get a "By tag:" section, before "Recurring:", when anything
in the period is tagged. It lists the 8 tags with the most hours, compared with
the same baseline as the projects. Untagged time is left out. An entry with
several tags counts toward each of them.

**Monthly report** (`--monthly`, on the 1st) — the last completed month, with
a 6-month sparkline per project and per recurring activity (its weekly rate):

```
June 2026
• Fitness: 10.0 h  +100% ↑  ▅▅▅▅▅█
Total: 18.0 h  +40% ↑  ▃▄▄▅▅█

Recurring:
• Yoga: 4× (0.9/wk)  ▄▅▄███ · avg 1h 15m
• Spanish: 4× (0.9/wk)  ▅▅▅▅▅▅ · avg 30m

% vs average of the previous 3 months · bars = last 6 months
```

**This week in past years** (`--year-ago`, Monday morning) — the week ahead,
Monday to Sunday, in each past year the archive covers. Each year's week
starts on the Monday nearest the same date, so the weekdays line up. It lists
hours per project, archived ones included, next to the average of the last 4
weeks, then the 8 activities with the most time that week. "since dropped"
marks a routine of that time not tracked in the last 8 weeks; "first time"
marks an activity first tracked that week and kept up for at least 4 weeks.
Years with nothing tracked are left out, and with none at all nothing is sent.

```
This week in past years
1–7 Dec 2025:
• Moving house: 9.5 h (now none)
• Fitness: 2.0 h (now 1.0 h/wk)
Activities:
• Moving house: 5× · 9h 30m
• Spanish: 2× · 1h 30m · since dropped, last 14 Mar
• Bouldering: 1× · 1h 15m · first time

27 Nov – 3 Dec 2023:
• Fitness: 2.0 h (now 1.0 h/wk)
```

**Lapsed routines** (`--session-gap`, daily) — a current routine that's gone
about twice its usual interval between active days without happening (never
less than 3 days; several entries on one day count once):

```
Yoga: 7 days since last time (Mon 22 Jun), usually every 3 days
```

Repeats at most every `ALERT_COOLDOWN_DAYS` per activity while the gap lasts.
If nothing at all has been tracked since the lapses began, it sends a single
"is the dashboard sync stuck?" line instead.

When no sync with Toggl has completed for `ALERT_STALE_HOURS`, each of these
first sends "Toggl Insights: archive not synced". The usual causes are an
expired token, a wrong workspace ID, a Toggl outage or a stopped dashboard.

## `/health`

Returns `503` if the SQLite archive isn't reachable, or if the background sync
thread's last successful run is older than 3 hours (before its first success:
if it started more than 3 hours ago). That catches a sync thread silently
stuck in an exception loop, which would otherwise just serve increasingly
stale data forever. Never flags staleness while the daily
history check runs (on the free tier's quota it can legitimately take hours).

## Deployment

GitHub Actions builds the image and publishes it to
`ghcr.io/mbologna/toggl-insights` (linux/amd64 and linux/arm64). It runs well
as a Deployment for the dashboard plus one CronJob per alert entrypoint
and one for `toggl-cleanup --scheduled`.

## Development

```sh
uv run pytest                     # with the coverage gate from pyproject.toml
uv run ruff check . && uv run ruff format --check .
uv run pre-commit install         # the same checks before each commit
uv run pre-commit run --all-files # ruff, mypy, bandit, hadolint, etc.
docker build -t toggl-insights .
```

Dependencies resolve only to releases at least 7 days old (`exclude-newer`
in `pyproject.toml`), and the image installs exactly what `uv.lock` pins.
To take a CVE fix released less than 7 days ago, add the package to
`exclude-newer-package` under `[tool.uv]` as `<name> = false`, run
`uv lock --upgrade-package <name>`, and remove the entry once the release
is a week old.

The skeleton (Dockerfile, CI, lint and test configuration) comes from
[python-app-template](https://github.com/mbologna/python-app-template);
Renovate proposes its updates as pull requests.

## Why not an existing tool

- Toggl's own reports, Goals (up to 4 in Toggl 2.0) and long-timer emails keep
  no full local archive. They have no year-over-year view, heatmap or
  hour-of-day charts, no nudge when a routine lapses, no cleanup of stub or
  once-a-day entries, and no delivery through Apprise.
- [solidtime](https://www.solidtime.io/) and [Kimai](https://www.kimai.org/)
  are time trackers. They would replace Toggl itself, not this dashboard.

Checked 2026-11-23.

## Versioning

Releases follow SemVer: [auto-release](https://github.com/mbologna/auto-release)
tags `vX.Y.Z` from the Conventional Commit types (`feat` minor; `fix`,
`perf`, `revert` patch; a breaking change major). A weekly CI run (Monday
06:00 UTC) tags the next version when such a commit landed, or a
maintenance patch when dependency updates are waiting; a CVE fix releases
on the push that brings it. Only a tag builds and pushes the image, as
`X.Y.Z`, `X.Y` and `latest`, with the version in its
`org.opencontainers.image.version` label. `version` in `pyproject.toml` is a
placeholder and stays `0.0.0`. See the
[versioning standard](https://github.com/mbologna/.github/blob/main/VERSIONING.md).

## Licence

MIT: see [LICENSE](LICENSE).

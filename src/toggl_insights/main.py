"""Toggl Insights — dashboard and trend alert server."""

import csv
import io
import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response

from toggl_insights.toggl import (
    LAST_SYNC_KEY,
    NO_TAG_ID,
    REPORT_ROUTINES,
    SCHEMA_VERSION_KEY,
    TogglArchive,
    TogglReportsClient,
    date_range_for_granularity,
    entry_day,
    ignored_tag_ids,
    local_today,
    local_tz,
    match_descriptions,
    number_map_env,
    recurring_descriptions,
    row_of,
    session_stats,
    visit_edge_stats,
    visit_span_stats,
    visit_stats,
)

# uvicorn only configures its own loggers: without a root handler, this app's
# INFO lines (sync counts, removed entries) never reached the pod log.
logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

load_dotenv()

_DASHBOARD_HTML = os.path.join(os.path.dirname(__file__), "templates", "dashboard.html")
# Put there by scripts/fetch_chartjs.py (the Dockerfile runs it), not kept in git.
_CHARTJS = os.path.join(os.path.dirname(__file__), "static", "chart.umd.min.js")
_DB_PATH = os.environ.get("TOGGL_DB_PATH", "/data/toggl.db")
# How far back the first full-history check reaches. The Reports API has
# no lower-bound floor (unlike /me/time_entries' ~90-day cap, confirmed
# directly against the live API), so this can safely be set deep in the past
# — an empty 366-day chunk still only costs one quota request.
_TOGGL_HISTORY_START_DATE = os.environ.get("TOGGL_HISTORY_START_DATE", "2006-01-01")
# meta keys: the earliest date a complete history check started from, and when
# the last complete one finished (UTC ISO).
_BACKFILL_FROM_KEY = "backfill_from"
_HISTORY_CHECKED_KEY = "history_checked_at"
# Local hour from which the daily history check is due: night, away from the
# daytime jobs that share Toggl's hourly quota.
_HISTORY_CHECK_HOUR = 3

_SYNC_INTERVAL_SECONDS = 3600
# Built API responses, by endpoint. The archive only changes when the
# background thread syncs, so they stay valid until it clears them.
_responses: dict[str, dict] = {}
_SESSIONS_WEEKLY_HISTORY_WEEKS = 26

# Set by _sync_archive_once() on every successful run; /health uses it to
# detect a background sync thread that's silently stuck in an exception loop
# (its failures are only logged — see _background_sync_loop — never surfaced
# otherwise).
_last_sync_completed_at: float | None = None
# When the sync thread started: until a first run succeeds, /health measures
# staleness from here, so a thread that never gets through is caught too.
_sync_started_at: float | None = None
# True while the full-history check runs: on the free tier's quota it can wait
# an hour per 402, holding up the hourly sync, which /health must not take for
# a stuck thread.
_history_check_running = False
_STALE_SYNC_AFTER_SECONDS = 3 * _SYNC_INTERVAL_SECONDS
# Largest share of the synced window's archived entries a single sync marks
# deleted at once; a bigger batch waits until the same entries have been
# missing for _CONFIRM_MISSING_HOURS (see _remove_deleted_entries).
_RECONCILE_MAX_FRACTION = 0.2
_CONFIRM_MISSING_HOURS = 20

GRANULARITIES = ["daily", "weekly", "monthly", "yearly"]

_client: TogglReportsClient | None = None
# Project and tag ids still unnamed after the last catalog refresh (deleted in
# Toggl, say): they don't trigger another until the daily forced one.
_unresolved_catalog_ids: set[tuple[str, int]] = set()


def _get_client() -> TogglReportsClient:
    global _client
    if _client is None:
        _client = TogglReportsClient(os.environ["TOGGL_API_TOKEN"], int(os.environ["TOGGL_WORKSPACE_ID"]))
    return _client


def _sync_archive_once() -> None:
    """Fetch the latest 90-day window, upsert it into the archive and drop
    archived entries that were deleted in Toggl (see _apply_window)."""
    global _last_sync_completed_at
    client = _get_client()
    archive = TogglArchive(_DB_PATH)
    start_date, end_date = date_range_for_granularity("daily")
    raw, complete = client.fetch_window(start_date, end_date)
    if complete:
        _apply_window(archive, raw, start_date, end_date)
    else:
        archive.upsert(raw)
        logger.warning("Incomplete Toggl fetch: not checking for deleted entries this run")
    _refresh_catalogs(archive, raw)
    if complete:
        archive.set_meta(LAST_SYNC_KEY, datetime.now(tz=UTC).isoformat())
    _responses.clear()
    logger.info("Synced %d entries (%s → %s)", len(raw), start_date, end_date)
    _last_sync_completed_at = time.monotonic()


def _refresh_catalogs(archive: TogglArchive, entries: list[dict], force: bool = False) -> None:
    """Fetch projects, tags and clients when forced (the daily history check),
    when the archive has none, or when the entries use ones it can't name yet,
    so a project created today is named within the hour."""
    global _unresolved_catalog_ids
    if not force and archive.unknown_catalog_ids(entries) <= _unresolved_catalog_ids:
        return
    catalogs = _get_client().get_catalogs()
    if catalogs is None:
        return
    archive.upsert_catalogs(catalogs)
    _unresolved_catalog_ids = archive.unknown_catalog_ids(entries)
    logger.info("Stored %s", ", ".join(f"{len(items)} {name}" for name, items in catalogs.items()))


def _apply_window(archive: TogglArchive, raw: list[dict], start_date: str, end_date: str) -> dict[str, int]:
    """Make the archive match a complete fetch of start_date..end_date: upsert it
    and mark deleted what Toggl no longer returns. Returns how many entries were
    added (an entry marked deleted that came back counts too), updated and
    removed, and how many removals are held for confirmation (see
    _remove_deleted_entries)."""
    before = archive.rows_by_id()
    stored = [e for e in raw if e.get("id") and e.get("stop")]
    added = sum(e["id"] not in before for e in stored)
    updated = sum(e["id"] in before and before[e["id"]] != row_of(e) for e in stored)
    archive.upsert(raw)
    removed, refused = _remove_deleted_entries(archive, raw, start_date, end_date)
    return {"added": added, "updated": updated, "removed": removed, "refused": refused}


def _remove_deleted_entries(archive: TogglArchive, raw: list[dict], start_date: str, end_date: str) -> tuple[int, int]:
    """Mark deleted the archived entries in the synced window that Toggl no
    longer returns. Returns (removed, held).

    upsert alone never forgets, so an entry deleted in Toggl would count in
    every stat forever. The window's first day is skipped: the API filters by
    the user's timezone, so entries near that boundary may fall either side.

    Up to _RECONCILE_MAX_FRACTION of the window is marked at once. A bigger
    batch (a deleted project, or an API anomaly) is held: each entry is marked
    only once it has been missing from complete fetches for
    _CONFIRM_MISSING_HOURS, which an anomaly rarely survives and a real
    deletion always does. Marked entries stay in the archive, and come back if
    Toggl ever returns them again.
    """
    first_day = (date.fromisoformat(start_date) + timedelta(days=1)).isoformat()
    missing = archive.ids_missing_from(first_day, end_date, {e["id"] for e in raw})
    if not missing:
        return 0, 0
    archived = archive.count_entries_between(first_day, end_date)
    if len(missing) <= _RECONCILE_MAX_FRACTION * archived:
        removed = archive.mark_deleted(missing)
        logger.info("Marked %d archived entries deleted in Toggl: %s", removed, missing)
        return removed, 0

    cutoff = datetime.now(tz=UTC) - timedelta(hours=_CONFIRM_MISSING_HOURS)
    since = archive.note_missing(missing)
    confirmed = [i for i in missing if since[i] <= cutoff]
    held = len(missing) - len(confirmed)
    removed = archive.mark_deleted(confirmed)
    if removed:
        logger.info("Marked %d archived entries deleted in Toggl, missing for %dh+", removed, _CONFIRM_MISSING_HOURS)
    if held:
        logger.warning(
            "Toggl no longer returns %d of %d archived entries (%s → %s): marking them deleted once they "
            "have been missing for %dh",
            held,
            archived,
            first_day,
            end_date,
            _CONFIRM_MISSING_HOURS,
        )
    return removed, held


def _check_history_if_due(now: datetime | None = None) -> None:
    """Compare the whole archive with Toggl once a day, and repair it.

    The hourly sync covers 90 days, so without this, edits and deletions of
    older entries never reached the archive, nor did history a broken fetch
    had skipped. Due once per local day from _HISTORY_CHECK_HOUR, and at once
    when no complete check is recorded, when TOGGL_HISTORY_START_DATE moved
    earlier than a complete check reached, or when the archive's schema
    version is older than TogglArchive.SCHEMA_VERSION (rows archived before
    lack the new fields). That first check starts from
    TOGGL_HISTORY_START_DATE; later ones from the day before the earliest
    archived entry, so the empty years before it aren't fetched every night.
    It also refreshes the projects, tags and clients. An incomplete fetch only
    upserts what came back (removing on a partial list could delete valid
    entries) and is retried at the next hourly run. Every attempt is recorded
    for the weekly cleanup report.
    """
    global _history_check_running
    archive = TogglArchive(_DB_PATH)
    tz = local_tz()
    now = now or datetime.now(tz)
    reached = archive.get_meta(_BACKFILL_FROM_KEY)
    last = archive.get_meta(_HISTORY_CHECKED_KEY)
    outdated = archive.schema_version() < TogglArchive.SCHEMA_VERSION
    from_start = reached is None or reached > _TOGGL_HISTORY_START_DATE or outdated
    new_day = last is None or (
        datetime.fromisoformat(last).astimezone(tz).date() < now.date() and now.hour >= _HISTORY_CHECK_HOUR
    )
    if not (from_start or new_day):
        return

    earliest = archive.get_earliest_entry_time()
    if from_start or earliest is None:
        start_date = _TOGGL_HISTORY_START_DATE
    else:
        start_date = (date.fromisoformat(earliest[:10]) - timedelta(days=1)).isoformat()
    if earliest is not None:
        start_date = min(start_date, earliest[:10])
    end_date = now.date().isoformat()

    logger.info("Checking the archive against Toggl (%s → %s)", start_date, end_date)
    _history_check_running = True
    try:
        raw, complete = _get_client().fetch_window(start_date, end_date)
    finally:
        _history_check_running = False
    if not complete:
        archive.upsert(raw)
        _responses.clear()
        archive.record_history_check(complete=False)
        logger.warning("History check incomplete: nothing removed, retrying at the next run")
        return

    counts = _apply_window(archive, raw, start_date, end_date)
    _refresh_catalogs(archive, raw, force=True)
    _responses.clear()
    archive.record_history_check(complete=True, **counts)
    if from_start:
        archive.set_meta(_BACKFILL_FROM_KEY, start_date)
    if outdated:
        archive.set_meta(SCHEMA_VERSION_KEY, str(TogglArchive.SCHEMA_VERSION))
    archive.set_meta(_HISTORY_CHECKED_KEY, datetime.now(tz=UTC).isoformat())
    logger.info(
        "History check: %d added, %d updated, %d removed, %d removals refused",
        counts["added"],
        counts["updated"],
        counts["removed"],
        counts["refused"],
    )


def _background_sync_loop() -> None:
    """Continuously keep the archive fresh, off the request path.

    Runs in its own thread so a 402 can block on Toggl's real hourly quota
    reset (via TogglReportsClient's retry/backoff) without ever stalling a
    live dashboard request. Each hour: the 90-day sync, then the daily
    full-history check when it is due (after the sync, so its counts are
    corrections rather than entries the sync would have brought anyway).
    """
    while True:
        try:
            _sync_archive_once()
        except Exception:
            logger.exception("Background Toggl sync failed")
        try:
            _check_history_if_due()
        except Exception:
            logger.exception("History check against Toggl failed")
        time.sleep(_SYNC_INTERVAL_SECONDS)


def _start_background_sync() -> None:
    global _sync_started_at
    if _sync_started_at is not None:
        return
    _sync_started_at = time.monotonic()
    threading.Thread(target=_background_sync_loop, daemon=True, name="toggl-sync").start()


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    _start_background_sync()
    yield


app = FastAPI(title="Toggl Insights", lifespan=_lifespan)


def _build_api_data() -> dict:
    """Aggregate all projects from the archive.

    The archive is kept fresh by a background thread (see
    _background_sync_loop), so this reads from SQLite only — no Toggl API
    calls, and so no risk of a request blocking on Toggl's rate limit.

    Response shape:
        {
            "projects": [{"id": 123, "name": "...", "color": "#..."}, ...],
            "daily":    [{"period": "2026-04-01", "123": 1.5, "456": 0.0, ...}, ...],
            "weekly":   [...],
            "monthly":  [...],
            "yearly":   [...],
            "targets":  {"123": 5.0, ...},
            "yearly_goals": {"123": 200.0, ...},
            "synced_at": "2026-04-01T10:00:00+00:00",  # last complete sync, or null
        }

    Projects are the archive's active ones, plus "No project" (id 0) when
    entries without one exist.
    """
    archive = TogglArchive(_DB_PATH)
    projects = archive.get_projects()

    result: dict = {
        "projects": projects,
        "synced_at": archive.get_meta(LAST_SYNC_KEY),
        "targets": number_map_env("TOGGL_WEEKLY_TARGETS"),
        "yearly_goals": number_map_env("TOGGL_YEARLY_GOALS"),
    }

    result.update(_period_tables({p["id"]: archive.get_entries(p["id"]) for p in projects}))
    return result


def _period_tables(entries_by_id: dict[int, list[dict]]) -> dict[str, list[dict]]:
    """Each granularity's rows {"period": ..., "<id>": hours, ...}, by period,
    with 0.0 for an id that has nothing in a period."""
    tables = {}
    for granularity in GRANULARITIES:
        periods: dict[str, dict] = {}
        for series_id, entries in entries_by_id.items():
            for item in TogglReportsClient.aggregate_by_period(entries, granularity):
                periods.setdefault(item["period"], {"period": item["period"]})[str(series_id)] = item["hours"]
        for row in periods.values():
            for series_id in entries_by_id:
                row.setdefault(str(series_id), 0.0)
        tables[granularity] = sorted(periods.values(), key=lambda x: x["period"])
    return tables


def _build_tags_data() -> dict:
    """Hours per tag, shaped like _build_api_data's project tables:

        {
            "tags":  [{"id": 7, "name": "..."}, ..., {"id": 0, "name": "No tag"}],
            "daily": [{"period": "2026-04-01", "7": 1.5, "0": 0.0, ...}, ...],
            "weekly": [...], "monthly": [...], "yearly": [...],
        }

    Only tags with entries are listed, by name, untagged time last; the ones
    TOGGL_IGNORED_TAGS names are left out, as if the entries didn't carry
    them. An entry
    with several tags counts toward each, so a period's tags can add up to
    more than its hours.
    """
    archive = TogglArchive(_DB_PATH)
    known_tags = archive.get_tags()
    by_tag = archive.get_tag_entries(ignored_tag_ids(known_tags))
    tags = [t for t in known_tags if t["id"] in by_tag]
    known = {t["id"] for t in tags}
    tags += [{"id": tag_id, "name": f"Tag {tag_id}"} for tag_id in by_tag if tag_id not in known | {NO_TAG_ID}]
    if NO_TAG_ID in by_tag:
        tags.append({"id": NO_TAG_ID, "name": "No tag"})
    return {"tags": tags, **_period_tables({t["id"]: by_tag[t["id"]] for t in tags})}


def _cached(key: str, build: Callable[[], dict]) -> dict:
    """The response for key, built once per sync."""
    if key not in _responses:
        _responses[key] = build()
    return _responses[key]


@app.get("/health")
def health() -> dict:
    try:
        TogglArchive(_DB_PATH).ping()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    last_success = _last_sync_completed_at if _last_sync_completed_at is not None else _sync_started_at
    if last_success is not None and not _history_check_running:
        stale_for = time.monotonic() - last_success
        if stale_for > _STALE_SYNC_AFTER_SECONDS:
            raise HTTPException(
                status_code=503,
                detail=f"background sync stale for {stale_for:.0f}s (no success in the last {_STALE_SYNC_AFTER_SECONDS}s)",
            )

    return {"status": "ok"}


@app.get("/api/data")
def api_data() -> dict:
    return _cached("data", _build_api_data)


@app.get("/api/tags")
def api_tags() -> dict:
    return _cached("tags", _build_tags_data)


@app.get("/api/heatmap")
def api_heatmap() -> dict:
    return _cached("heatmap", _build_heatmap_data)


def _build_heatmap_data() -> dict:
    archive = TogglArchive(_DB_PATH)
    daily_target_raw = os.environ.get("TOGGL_DAILY_TARGET_HOURS", "")
    return {
        "days": archive.get_daily_totals(),
        "last_entry_iso": archive.get_last_entry_time(),
        "daily_target": float(daily_target_raw) if daily_target_raw else None,
    }


@app.get("/api/hours")
def api_hours() -> dict:
    return _cached("hours", lambda: {"slots": TogglArchive(_DB_PATH).get_hourofday_totals()})


def _build_sessions_data(archive: TogglArchive, today: date) -> dict:
    """Session stats for each recurring entry description (see recurring_descriptions).

    Response shape:
        {
            "descriptions": [
                {
                    "description": "...",
                    "last_4_weeks":  {"count": 3, "avg_secs": ..., ...},
                    "last_12_weeks": {...},
                    "all_time":      {...},
                    "weekly": [{"period": "2026-W26", "count": 3, "avg_secs": 4500}, ...],
                },
                ...
            ]
        }
    """
    weekly_since = today - timedelta(weeks=_SESSIONS_WEEKLY_HISTORY_WEEKS)
    recent = archive.get_described_entries(since=weekly_since.isoformat())
    result = []
    for description in recurring_descriptions(recent, today, REPORT_ROUTINES):
        entries = [e for e in archive.get_description_entries(description) if e["duration"] > 0]
        dated = [(entry_day(e), e) for e in entries]

        weeks: dict[str, list[dict]] = {}
        for entry_date, entry in dated:
            if entry_date >= weekly_since:
                weeks.setdefault(TogglReportsClient._period_key(entry_date, "weekly"), []).append(entry)

        result.append(
            {
                "description": description,
                "last_4_weeks": session_stats([e for d, e in dated if d > today - timedelta(weeks=4)]),
                "last_12_weeks": session_stats([e for d, e in dated if d > today - timedelta(weeks=12)]),
                "all_time": session_stats(entries),
                "weekly": [
                    {"period": period, "count": stats["count"], "avg_secs": stats["avg_secs"]}
                    for period, stats in ((p, session_stats(es)) for p, es in sorted(weeks.items()))
                ],
            }
        )
    return {"descriptions": result}


@app.get("/api/sessions")
def api_sessions() -> dict:
    return _cached("sessions", lambda: _build_sessions_data(TogglArchive(_DB_PATH), local_today()))


def _build_typical_session(
    archive: TogglArchive,
    query: str,
    weeks: int,
    today: date,
    mode: Literal["sum", "span", "visit"] = "sum",
    edge: str | None = None,
) -> dict:
    """Typical length of one description's visits over the last `weeks` full weeks.

    A visit is one local day. `mode="sum"` adds up that day's entries (a timer
    split by mistake still counts once); `mode="span"` measures from the first
    entry's start to the last one's stop, for a stay tracked only at its edges;
    `mode="visit"` runs from the `edge` entry before (arriving) to the one after
    (leaving), like the drives around a gym visit (visit_edge_stats).

    `query` is matched by match_descriptions (case, emoji and punctuation
    ignored), so callers that can't easily send emoji (an iOS Shortcut) can pass
    the title's words. Today is left out: it is usually still in progress. Raises
    404 when nothing matches and 409 when the query matches more than one
    description, and 422 for mode="visit" without an edge.
    """
    if mode == "visit" and not edge:
        raise HTTPException(status_code=422, detail='mode "visit" needs an edge, like edge=driving')
    since = today - timedelta(weeks=weeks)
    entries = [e for e in archive.get_described_entries(since=since.isoformat()) if since <= entry_day(e) < today]
    matches = match_descriptions(query, (e["description"] for e in entries))
    if not matches:
        raise HTTPException(status_code=404, detail=f"no entries matching {query!r} in the last {weeks} weeks")
    if len(matches) > 1:
        raise HTTPException(
            status_code=409, detail={"error": f"{query!r} matches several descriptions", "matches": matches}
        )

    (description,) = matches
    matching = [e for e in entries if e["description"] == description]
    extra = {}
    if mode == "visit":
        edges = match_descriptions(edge or "", (e["description"] for e in entries))
        if not edges:
            raise HTTPException(status_code=404, detail=f"no entries matching edge {edge!r} in the last {weeks} weeks")
        stats = visit_edge_stats(matching, [e for e in entries if e["description"] in edges])
        if not stats["count"]:
            raise HTTPException(status_code=404, detail=f"no {description!r} day with {edge!r} on both sides")
        final = stats["final"]
        extra = {
            "edges": edges,
            # the last matching entry of each visit (the gym: shower and changing), median and range
            "final_minutes": round(final["median_secs"] / 60),
            "final_median_secs": final["median_secs"],
            "final_min_secs": final["min_secs"],
            "final_max_secs": final["max_secs"],
        }
    else:
        stats = visit_span_stats(matching) if mode == "span" else visit_stats(matching)
    return {
        "description": description,
        "mode": mode,
        **extra,
        "weeks": weeks,
        "since": since.isoformat(),
        "until": (today - timedelta(days=1)).isoformat(),
        "visits": stats["count"],
        "minutes": round(stats["median_secs"] / 60),
        "median_secs": stats["median_secs"],
        "avg_secs": stats["avg_secs"],
        "min_secs": stats["min_secs"],
        "max_secs": stats["max_secs"],
    }


@app.get("/api/sessions/typical")
def api_sessions_typical(
    description: Annotated[str, Query(min_length=1)],
    weeks: Annotated[int, Query(ge=1, le=52)] = 4,
    mode: Literal["sum", "span", "visit"] = "sum",
    edge: Annotated[str | None, Query(min_length=1)] = None,
) -> dict:
    return _build_typical_session(TogglArchive(_DB_PATH), description, weeks, local_today(), mode, edge)


def _build_export(archive: TogglArchive, include_deleted: bool) -> dict:
    """The whole archive: every catalog and every entry with all its fields
    (project and tags by id; deleted_at set on entries deleted in Toggl)."""
    return {
        "exported_at": datetime.now(tz=UTC).isoformat(),
        "synced_at": archive.get_meta(LAST_SYNC_KEY),
        "projects": [p for p in archive.get_projects(include_archived=True) if p["id"]],
        "tags": archive.get_tags(),
        "clients": archive.get_clients(),
        "entries": [
            {**{k: v for k, v in e.items() if k != "start_iso"}, "start": e["start_iso"]}
            for e in archive.entries(include_deleted=include_deleted)
        ],
    }


_EXPORT_COLUMNS = [
    "id",
    "start",
    "duration_secs",
    "description",
    "project",
    "tags",
    "task_id",
    "billable",
    "deleted_at",
]


def _export_csv(data: dict) -> str:
    """One row per entry, with project and tag names in place of ids."""
    projects = {p["id"]: p["name"] for p in data["projects"]}
    tags = {t["id"]: t["name"] for t in data["tags"]}
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=_EXPORT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for e in data["entries"]:
        writer.writerow(
            {
                **e,
                "project": projects.get(e["project_id"], ""),
                "tags": "; ".join(tags.get(t, f"Tag {t}") for t in e["tag_ids"]),
            }
        )
    return out.getvalue()


@app.get("/api/export", response_model=None)
def api_export(
    format: Literal["json", "csv"] = "json",
    include_deleted: bool = False,
) -> dict | Response:
    data = _build_export(TogglArchive(_DB_PATH), include_deleted)
    if format == "json":
        return data
    filename = f"toggl-insights-{data['exported_at'][:10]}.csv"
    return Response(
        _export_csv(data),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/", response_class=FileResponse)
def dashboard() -> FileResponse:
    return FileResponse(_DASHBOARD_HTML, media_type="text/html")


@app.get("/static/chart.umd.min.js", response_class=FileResponse)
def chartjs() -> FileResponse:
    if not os.path.exists(_CHARTJS):
        raise HTTPException(status_code=404, detail="Chart.js missing: run scripts/fetch_chartjs.py")
    return FileResponse(_CHARTJS, media_type="text/javascript")


def serve() -> None:
    """Console script toggl-insights, the image's entry point: the dashboard on $PORT (8080)."""
    import uvicorn

    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)  # nosec B104: a container port, reached through the Service

"""Toggl Reports API client — read-only time entry fetching and aggregation."""

import fnmatch
import json
import logging
import os
import re
import sqlite3
import statistics
import time
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://api.track.toggl.com/api/v9"
REPORTS_BASE_URL = "https://api.track.toggl.com/reports/api/v3"
DEFAULT_TIMEOUT = (3.05, 10)
RATE_LIMIT_MAX_RETRIES = 3
REPORTS_PAGE_SIZE = 1000
RATE_LIMIT_RETRY_DELAY_SECONDS = 30  # fallback when Toggl doesn't send a reset hint
RATE_LIMIT_RETRY_BUFFER_SECONDS = 2
# Toggl's per-second leaky bucket (HTTP 429): its documented safe pace is 1 request/s.
LEAKY_BUCKET_INTERVAL_SECONDS = 1.0
LEAKY_BUCKET_RETRY_SECONDS = 2


def _rate_limit_wait_seconds(response: requests.Response | None) -> int:
    """Seconds to wait before retrying a 402, honoring Toggl's quota-reset hint.

    Toggl's free plan enforces an hourly quota, not a short burst limit — a 402
    response carries an X-Toggl-Quota-Resets-In header (seconds) telling us
    exactly when it clears, which can be up to ~3600s. Fall back to the fixed
    delay if the header is missing or unparseable.
    """
    reset_in = response.headers.get("x-toggl-quota-resets-in") if response is not None else None
    if reset_in is not None:
        try:
            return int(reset_in) + RATE_LIMIT_RETRY_BUFFER_SECONDS
        except ValueError:
            pass
    return RATE_LIMIT_RETRY_DELAY_SECONDS


class TogglReportsClient:
    """Read-only Toggl client for fetching and aggregating time entries."""

    def __init__(self, api_token: str, workspace_id: int) -> None:
        self.api_token = api_token
        self.workspace_id = workspace_id

    def _fetch_reports_page(self, start_date: str, end_date: str) -> tuple[list[dict], bool, bool]:
        """First page of the Reports API's detailed search, flattened to this
        client's entry shape ({id, project_id, description, task_id, billable,
        tag_ids, start, stop, duration}).
        Returns (entries, truncated, ok): truncated when more entries matched
        than one page holds; ok is False when the page could not be fetched
        (errors are logged, never raised).

        Unlike /me/time_entries (capped at ~90 days on start_date/since/before,
        confirmed directly against the live API), this endpoint has no such
        floor — only a 366-day span per request, enforced by the caller. Both
        dates are inclusive and start_date must be before end_date.
        """
        body: dict[str, str | int] = {"start_date": start_date, "end_date": end_date, "page_size": REPORTS_PAGE_SIZE}

        for attempt in range(RATE_LIMIT_MAX_RETRIES + 1):
            try:
                response = requests.post(
                    f"{REPORTS_BASE_URL}/workspace/{self.workspace_id}/search/time_entries",
                    json=body,
                    auth=(self.api_token, "api_token"),
                    timeout=DEFAULT_TIMEOUT,
                )
                response.raise_for_status()
                rows = response.json()
                entries = []
                for row in rows:
                    shared = {
                        "project_id": row.get("project_id"),
                        "description": row.get("description") or "",
                        "task_id": row.get("task_id"),
                        "billable": bool(row.get("billable")),
                        "tag_ids": sorted(row.get("tag_ids") or []),
                    }
                    for te in row.get("time_entries", []):
                        entries.append(
                            {
                                "id": te["id"],
                                **shared,
                                "start": te["start"],
                                "stop": te.get("stop"),
                                "duration": te.get("seconds", 0),
                            }
                        )

                return entries, response.headers.get("x-next-id") is not None, True
            except requests.exceptions.HTTPError as exc:
                is_rate_limited = exc.response is not None and exc.response.status_code == 402
                if is_rate_limited and attempt < RATE_LIMIT_MAX_RETRIES:
                    delay = _rate_limit_wait_seconds(exc.response)
                    logger.warning(
                        "Toggl rate limit reached. Retrying in %ds (%d/%d)...",
                        delay,
                        attempt + 1,
                        RATE_LIMIT_MAX_RETRIES,
                    )
                    time.sleep(delay)
                    continue
                logger.error("Failed to fetch Toggl entries: %s", exc)
                return [], False, False
            except requests.exceptions.RequestException as exc:
                logger.error("Failed to fetch Toggl entries: %s", exc)
                return [], False, False
        return [], False, False

    def _fetch_chunk(self, start_date: str, end_date: str) -> tuple[list[dict], bool]:
        """Fetch every entry in one date range (≤367 days). Returns (entries, complete).

        Never follows the API's next-page cursor (the X-Next-* headers fed back
        as first_id/first_row_number/first_timestamp): it skips entries. Checked
        live on 2026-10-25, page 2 of a 13-month range began five months after
        page 1 ended, with or without an explicit order_by/order_dir, so every
        fetch of more than one page had silently lost months of history. A
        range that doesn't fit one page is instead split in half, and each half
        fetched the same way, until every request fits.
        """
        entries, truncated, ok = self._fetch_reports_page(start_date, end_date)
        if not ok:
            return [], False
        if not truncated:
            return entries, True
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        # Both halves must keep start < end: a span under 3 days can't split.
        if (end - start).days < 3:
            logger.error("More than %d Toggl entries between %s and %s", REPORTS_PAGE_SIZE, start_date, end_date)
            return entries, False
        mid = start + (end - start) // 2
        first, first_complete = self._fetch_chunk(start.isoformat(), mid.isoformat())
        second, second_complete = self._fetch_chunk((mid + timedelta(days=1)).isoformat(), end_date)
        return first + second, first_complete and second_complete

    def _fetch_entries(self, start_date: str, end_date: str) -> tuple[list[dict], bool]:
        """Fetch all time entries in the date range, splitting into 366-day chunks.

        Returns (entries, complete), complete only if every chunk was. A last
        chunk of a single day is asked for together with the day before (the
        API needs start_date < end_date); entries are de-duplicated by id.
        """
        chunk_days = 366
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        by_id: dict[int, dict] = {}
        all_complete = True
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(days=chunk_days), end)
            query_start = chunk_start if chunk_start < chunk_end else chunk_start - timedelta(days=1)
            entries, complete = self._fetch_chunk(query_start.isoformat(), chunk_end.isoformat())
            by_id.update((e["id"], e) for e in entries)
            all_complete = all_complete and complete
            chunk_start = chunk_end + timedelta(days=1)
        return list(by_id.values()), all_complete

    def get_catalogs(self) -> dict[str, list[dict]] | None:
        """This workspace's projects (archived ones too), tags and clients, or None
        when any of them failed to load (logged), so the caller keeps what it has.
        /me requests draw on the user's quota, not the workspace's."""
        catalogs: dict[str, list[dict]] = {}
        for name, params in (("projects", {"include_archived": "true"}), ("tags", {}), ("clients", {})):
            try:
                response = requests.get(
                    f"{BASE_URL}/me/{name}", params=params, auth=(self.api_token, "api_token"), timeout=DEFAULT_TIMEOUT
                )
                response.raise_for_status()
                items = response.json() or []
            except requests.exceptions.RequestException as exc:
                logger.error("Failed to fetch Toggl %s: %s", name, exc)
                return None
            # Clients name their workspace wid, projects and tags workspace_id.
            catalogs[name] = [i for i in items if i.get("workspace_id", i.get("wid")) == self.workspace_id]
        return catalogs

    def fetch_window(self, start_date: str, end_date: str) -> tuple[list[dict], bool]:
        """Every completed time entry in the date range (all projects), and whether
        every page arrived. Only a complete fetch can tell an entry deleted in
        Toggl apart from one that just failed to load."""
        entries, complete = self._fetch_entries(start_date, end_date)
        return [e for e in entries if e.get("stop")], complete

    @staticmethod
    def _entry_hours(entry: dict) -> float:
        """Return the duration of an entry in hours (positive)."""
        duration: int = entry.get("duration", 0)
        return max(duration, 0) / 3600.0

    @staticmethod
    def _period_key(entry_date: date, granularity: str) -> str:
        """Compute the period string for a given date and granularity."""
        if granularity == "daily":
            return entry_date.strftime("%Y-%m-%d")
        if granularity == "weekly":
            # ISO week: e.g. "2026-W26"
            iso = entry_date.isocalendar()
            return f"{iso.year}-W{iso.week:02d}"
        if granularity == "monthly":
            return entry_date.strftime("%Y-%m")
        if granularity == "yearly":
            return entry_date.strftime("%Y")
        raise ValueError(f"Unknown granularity: {granularity!r}")

    @staticmethod
    def aggregate_by_period(entries: list[dict], granularity: str) -> list[dict]:
        """Aggregate entries into period buckets.

        Args:
            entries: Time entry dicts with start and duration (as TogglArchive.get_entries returns them).
            granularity: One of "daily", "weekly", "monthly", "yearly".

        Returns:
            List of {"period": str, "hours": float} dicts sorted by period ascending.
        """
        buckets: dict[str, float] = {}
        for entry in entries:
            entry_date = entry_day(entry)
            period = TogglReportsClient._period_key(entry_date, granularity)
            buckets[period] = buckets.get(period, 0.0) + TogglReportsClient._entry_hours(entry)

        return [{"period": p, "hours": round(h, 4)} for p, h in sorted(buckets.items())]


class TogglQuotaExhausted(Exception):
    """Toggl's hourly quota ran out and the client was told not to wait for it."""


class TogglWriteClient:
    """The few Toggl writes cleanup.py needs. Kept apart from TogglReportsClient,
    which the dashboard and alerts use and which never changes anything in Toggl.

    Errors raise: a cleanup run must stop at the first failed write, not carry on
    past it. A 402 (hourly quota) is waited out like the reader does, or raises
    TogglQuotaExhausted when wait_on_quota is False (a CronJob can't wait an
    hour). Requests are paced to Toggl's 1/s leaky bucket, and a 429 is retried.
    """

    CREATED_WITH = "toggl-insights"

    def __init__(self, api_token: str, workspace_id: int, wait_on_quota: bool = True) -> None:
        self.api_token = api_token
        self.workspace_id = workspace_id
        self.wait_on_quota = wait_on_quota
        # Workspace requests left this hour, from the last workspace response's
        # X-Toggl-Quota-Remaining (None until one arrives). /me requests have a
        # quota of their own, so they don't update it.
        self.quota_remaining: int | None = None
        self._next_request_at = 0.0

    def _request(self, method: str, path: str, body: dict | None = None) -> dict | None:
        for attempt in range(RATE_LIMIT_MAX_RETRIES + 1):
            pause = self._next_request_at - time.monotonic()
            if pause > 0:
                time.sleep(pause)
            response = requests.request(
                method, f"{BASE_URL}{path}", json=body, auth=(self.api_token, "api_token"), timeout=DEFAULT_TIMEOUT
            )
            self._next_request_at = time.monotonic() + LEAKY_BUCKET_INTERVAL_SECONDS
            if not path.startswith("/me/"):
                remaining = response.headers.get("x-toggl-quota-remaining")
                if remaining is not None and remaining.isdigit():
                    self.quota_remaining = int(remaining)
            retrying = attempt < RATE_LIMIT_MAX_RETRIES
            if response.status_code == 429 and retrying:
                logger.warning("Toggl leaky bucket full. Retrying in %ds...", LEAKY_BUCKET_RETRY_SECONDS)
                time.sleep(LEAKY_BUCKET_RETRY_SECONDS)
                self._next_request_at = 0.0
                continue
            if response.status_code == 402:
                if not self.wait_on_quota:
                    reset_in = response.headers.get("x-toggl-quota-resets-in", "?")
                    raise TogglQuotaExhausted(f"Toggl quota used up, resets in {reset_in}s")
                if retrying:
                    delay = _rate_limit_wait_seconds(response)
                    logger.warning(
                        "Toggl rate limit reached. Retrying in %ds (%d/%d)...",
                        delay,
                        attempt + 1,
                        RATE_LIMIT_MAX_RETRIES,
                    )
                    time.sleep(delay)
                    self._next_request_at = 0.0
                    continue
            response.raise_for_status()
            return response.json() if response.content else None
        raise RuntimeError("unreachable: the last attempt always returns or raises")

    def get_entry(self, entry_id: int) -> dict | None:
        """The entry as Toggl has it, or None if it no longer exists."""
        try:
            entry = self._request("GET", f"/me/time_entries/{entry_id}")
        except requests.exceptions.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            raise
        if not entry:
            raise RuntimeError(f"Toggl returned no time entry {entry_id}")
        return entry

    def delete_entry(self, entry_id: int) -> None:
        self._request("DELETE", f"/workspaces/{self.workspace_id}/time_entries/{entry_id}")

    def update_duration(self, entry_id: int, start: str, duration_secs: int) -> None:
        """Keep the entry's start, set its duration (and the matching stop)."""
        start_utc = parse_iso(start).astimezone(UTC)
        self._request(
            "PUT",
            f"/workspaces/{self.workspace_id}/time_entries/{entry_id}",
            {
                "start": _toggl_utc(start_utc),
                "stop": _toggl_utc(start_utc + timedelta(seconds=duration_secs)),
                "duration": duration_secs,
            },
        )

    def create_entry(self, original: dict) -> dict:
        """Re-create a deleted entry from the copy get_entry returned (it gets a new id)."""
        body = {
            "created_with": self.CREATED_WITH,
            "workspace_id": self.workspace_id,
            "start": _toggl_utc(parse_iso(original["start"]).astimezone(UTC)),
            "duration": original["duration"],
        }
        for key in ("project_id", "task_id", "description", "billable", "tag_ids"):
            if original.get(key) is not None:
                body[key] = original[key]
        created = self._request("POST", f"/workspaces/{self.workspace_id}/time_entries", body)
        if not created:
            raise RuntimeError("Toggl returned no time entry for the re-created entry")
        return created


def parse_iso(value: str) -> datetime:
    """A Toggl timestamp (offset or Z suffix) as an aware datetime."""
    return datetime.fromisoformat(value)


def entry_day(entry: dict) -> date:
    """The day an entry started, in the offset Toggl gave its timestamp (the
    Toggl profile's timezone), the same day the archive's SQL groups it under."""
    return parse_iso(entry["start"]).date()


def local_tz() -> ZoneInfo:
    """ALERT_TIMEZONE (default UTC): it decides what today is, and when the
    night-time history check runs. Entry days come from Toggl (entry_day)."""
    return ZoneInfo(os.environ.get("ALERT_TIMEZONE") or "UTC")


def local_today() -> date:
    return datetime.now(local_tz()).date()


def _toggl_utc(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


# Entries without a project are archived under this project_id; untagged
# ones are grouped under NO_TAG_ID.
NO_PROJECT_ID = 0
NO_TAG_ID = 0
# meta keys: the archive's schema version (main runs a full history check
# when it is older than TogglArchive.SCHEMA_VERSION), and when the last
# complete sync with Toggl finished (UTC ISO).
SCHEMA_VERSION_KEY = "schema_version"
LAST_SYNC_KEY = "last_sync_at"


def row_of(entry: dict) -> tuple:
    """A fetched entry as the archive stores it: (project_id, start_iso,
    duration_secs, description, task_id, billable, tag_ids), with tag_ids as a
    JSON list."""
    return (
        entry.get("project_id") or NO_PROJECT_ID,
        entry["start"],
        max(entry.get("duration", 0), 0),
        entry.get("description") or "",
        entry.get("task_id"),
        int(bool(entry.get("billable"))),
        json.dumps(sorted(entry.get("tag_ids") or [])),
    )


class TogglArchive:
    """SQLite copy of the workspace's time entries, projects, tags and clients.

    main.py's background thread keeps it in line with Toggl: an hourly sync of
    the last 90 days and a daily check of the whole history. Columns added
    since the first version are migrated in place in __init__; rows archived
    before then get their values from the full history check that a schema
    version bump triggers.

    Nothing is ever deleted: an entry gone from Toggl gets a deleted_at
    timestamp, and the live_entries view, which every statistic reads, leaves
    it out. Upserting it again (Toggl returning it after all) brings it back.
    """

    SCHEMA_VERSION = 2
    # Columns added after the first version, with their declarations.
    _ADDED_COLUMNS = {
        "description": "TEXT",
        "task_id": "INTEGER",
        "billable": "INTEGER NOT NULL DEFAULT 0",
        "tag_ids": "TEXT NOT NULL DEFAULT '[]'",
        "deleted_at": "TEXT",
    }

    _SCHEMA = """
        CREATE TABLE IF NOT EXISTS time_entries (
            id              INTEGER PRIMARY KEY,
            project_id      INTEGER NOT NULL,
            start_iso       TEXT    NOT NULL,
            duration_secs   INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_project ON time_entries (project_id);
        CREATE INDEX IF NOT EXISTS idx_day_project
            ON time_entries (substr(start_iso, 1, 10), project_id);
        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS history_checks (
            checked_at  TEXT    PRIMARY KEY,
            complete    INTEGER NOT NULL,
            added       INTEGER NOT NULL DEFAULT 0,
            updated     INTEGER NOT NULL DEFAULT 0,
            removed     INTEGER NOT NULL DEFAULT 0,
            refused     INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS projects (
            id          INTEGER PRIMARY KEY,
            name        TEXT    NOT NULL,
            color       TEXT    NOT NULL DEFAULT '',
            active      INTEGER NOT NULL DEFAULT 1,
            client_id   INTEGER
        );
        CREATE TABLE IF NOT EXISTS tags (
            id    INTEGER PRIMARY KEY,
            name  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS clients (
            id    INTEGER PRIMARY KEY,
            name  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS missing_entries (
            id     INTEGER PRIMARY KEY,
            since  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alert_cooldowns (
            alert_type  TEXT    NOT NULL,
            project_id  INTEGER NOT NULL,
            last_alerted TEXT   NOT NULL,
            PRIMARY KEY (alert_type, project_id)
        );
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(self._SCHEMA)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(time_entries)")}
            for name, declaration in self._ADDED_COLUMNS.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE time_entries ADD COLUMN {name} {declaration}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_description ON time_entries (description)")
            # After the migrations: the view needs deleted_at to exist.
            conn.execute(
                "CREATE VIEW IF NOT EXISTS live_entries AS SELECT * FROM time_entries WHERE deleted_at IS NULL"
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """A connection whose block commits (or rolls back) and that is then
        closed: sqlite3's own context manager only ends the transaction."""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            yield conn

    def upsert(self, raw_entries: list[dict]) -> int:
        """Upsert completed entries (with or without a project) into the archive.
        An entry marked deleted that comes back is live again.

        Returns the number of rows written.
        """
        rows = [(e["id"], *row_of(e)) for e in raw_entries if e.get("stop") and e.get("id")]
        if not rows:
            return 0
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO time_entries "
                "(id, project_id, start_iso, duration_secs, description, task_id, billable, tag_ids) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.executemany("DELETE FROM missing_entries WHERE id = ?", [(r[0],) for r in rows])
        return len(rows)

    def upsert_catalogs(self, catalogs: dict[str, list[dict]]) -> None:
        """Store get_catalogs()' projects, tags and clients. Nothing is ever
        removed, so old entries keep their names."""
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO projects (id, name, color, active, client_id) VALUES (?, ?, ?, ?, ?)",
                [
                    (p["id"], p.get("name") or "", p.get("color") or "", int(p.get("active", True)), p.get("client_id"))
                    for p in catalogs.get("projects", [])
                ],
            )
            for table in ("tags", "clients"):
                conn.executemany(
                    f"INSERT OR REPLACE INTO {table} (id, name) VALUES (?, ?)",  # nosec B608: a fixed table name
                    [(item["id"], item.get("name") or "") for item in catalogs.get(table, [])],
                )

    def get_projects(self, include_archived: bool = False) -> list[dict]:
        """Active projects ({id, name, color}) by name, then "No project" when
        entries without one are archived. include_archived adds the archived
        ones, and each project's active flag and client_id."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            if include_archived:
                rows = conn.execute(
                    "SELECT id, name, color, active, client_id FROM projects ORDER BY name COLLATE NOCASE, id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, name, color FROM projects WHERE active ORDER BY name COLLATE NOCASE, id"
                ).fetchall()
            orphans = conn.execute(
                "SELECT 1 FROM live_entries WHERE project_id = ? LIMIT 1", (NO_PROJECT_ID,)
            ).fetchone()
        projects = [dict(r) for r in rows]
        if orphans:
            projects.append({"id": NO_PROJECT_ID, "name": "No project", "color": ""})
        return projects

    def get_clients(self) -> list[dict]:
        """Every known client ({id, name}) by name."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT id, name FROM clients ORDER BY name COLLATE NOCASE, id")]

    def get_tags(self) -> list[dict]:
        """Every known tag ({id, name}) by name."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT id, name FROM tags ORDER BY name COLLATE NOCASE, id")]

    def unknown_catalog_ids(self, entries: list[dict]) -> set[tuple[str, int]]:
        """("project" | "tag", id) for each project or tag the entries use that the
        archive has no name for. ("projects", 0) when it knows no project at all."""
        with self._connect() as conn:
            projects = {r[0] for r in conn.execute("SELECT id FROM projects")}
            tags = {r[0] for r in conn.execute("SELECT id FROM tags")}
        unknown = set() if projects else {("projects", 0)}
        for e in entries:
            if (e.get("project_id") or NO_PROJECT_ID) not in projects | {NO_PROJECT_ID}:
                unknown.add(("project", e["project_id"]))
            unknown |= {("tag", t) for t in e.get("tag_ids") or [] if t not in tags}
        return unknown

    def get_entries(self, project_id: int) -> list[dict]:
        """Return all archived entries for a project in aggregate-compatible format."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT start_iso, duration_secs FROM live_entries WHERE project_id = ? ORDER BY start_iso",
                (project_id,),
            ).fetchall()
        return [{"start": r["start_iso"], "duration": r["duration_secs"]} for r in rows]

    def get_tag_entries(self, ignored: Iterable[int] = ()) -> dict[int, list[dict]]:
        """Archived entries ({start, duration}) by tag id, leaving out the ignored
        tags; entries with no other tag go under NO_TAG_ID. An entry with several
        tags is listed under each."""
        skip = set(ignored)
        with self._connect() as conn:
            rows = conn.execute("SELECT tag_ids, start_iso, duration_secs FROM live_entries ORDER BY start_iso")
            by_tag: dict[int, list[dict]] = {}
            for tag_ids, start, duration in rows:
                entry = {"start": start, "duration": duration}
                for tag_id in [t for t in json.loads(tag_ids) if t not in skip] or [NO_TAG_ID]:
                    by_tag.setdefault(tag_id, []).append(entry)
        return by_tag

    def get_description_entries(self, description: str) -> list[dict]:
        """Return all archived entries (any project) whose description matches exactly."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT start_iso, duration_secs FROM live_entries WHERE description = ? ORDER BY start_iso",
                (description,),
            ).fetchall()
        return [{"start": r["start_iso"], "duration": r["duration_secs"]} for r in rows]

    def get_described_entries(self, since: str) -> list[dict]:
        """Archived entries (any project) with a non-empty description, started on/after `since` (ISO date)."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, description, start_iso, duration_secs FROM live_entries "
                "WHERE description != '' AND start_iso >= ? AND duration_secs > 0 ORDER BY start_iso",
                (since,),
            ).fetchall()
        return [
            {"id": r["id"], "description": r["description"], "start": r["start_iso"], "duration": r["duration_secs"]}
            for r in rows
        ]

    def ids_missing_from(self, start_day: str, end_day: str, present_ids: set[int]) -> list[int]:
        """Archived ids that started on local days start_day..end_day (inclusive)
        but are not in present_ids, i.e. no longer in Toggl if present_ids is a
        complete fetch of that range."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM live_entries WHERE substr(start_iso, 1, 10) BETWEEN ? AND ? ORDER BY start_iso",
                (start_day, end_day),
            ).fetchall()
        return [r[0] for r in rows if r[0] not in present_ids]

    def count_entries_between(self, start_day: str, end_day: str) -> int:
        """Number of archived entries that started on local days start_day..end_day (inclusive)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM live_entries WHERE substr(start_iso, 1, 10) BETWEEN ? AND ?",
                (start_day, end_day),
            ).fetchone()
        return row[0]

    def mark_deleted(self, ids: Iterable[int]) -> int:
        """Mark live archived entries as deleted in Toggl (now). Returns how many were."""
        now = datetime.now(tz=UTC).isoformat()
        rows = [(now, i) for i in ids]
        if not rows:
            return 0
        with self._connect() as conn:
            cursor = conn.executemany(
                "UPDATE time_entries SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL", rows
            )
            conn.executemany("DELETE FROM missing_entries WHERE id = ?", [(i,) for _, i in rows])
        return cursor.rowcount

    def note_missing(self, ids: Iterable[int]) -> dict[int, datetime]:
        """Record that these archived entries were missing from a complete fetch,
        keeping the first time each was, and return that time for each."""
        ids = list(ids)
        now = datetime.now(tz=UTC).isoformat()
        with self._connect() as conn:
            conn.executemany("INSERT OR IGNORE INTO missing_entries (id, since) VALUES (?, ?)", [(i, now) for i in ids])
            since = dict(conn.execute("SELECT id, since FROM missing_entries"))
        return {i: datetime.fromisoformat(since[i]) for i in ids}

    def entries(self, include_deleted: bool = False, ids: Iterable[int] | None = None) -> list[dict]:
        """Archived entries with every stored field, by start: live ones, or all
        with their deleted_at; only the given ids if any."""
        table = "time_entries" if include_deleted else "live_entries"
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, project_id, start_iso, duration_secs, description, task_id, billable, tag_ids, "  # nosec B608: a fixed table name
                f"deleted_at FROM {table} ORDER BY start_iso"
            ).fetchall()
        wanted = set(ids) if ids is not None else None
        return [
            {**dict(r), "billable": bool(r["billable"]), "tag_ids": json.loads(r["tag_ids"])}
            for r in rows
            if wanted is None or r["id"] in wanted
        ]

    def rows_by_id(self) -> dict[int, tuple]:
        """Every archived entry as id -> the tuple row_of() gives a fetched entry,
        to tell what an upsert changes."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, project_id, start_iso, duration_secs, description, task_id, billable, tag_ids "
                "FROM live_entries"
            )
            return {r[0]: tuple(r[1:]) for r in rows}

    def record_history_check(
        self, complete: bool, added: int = 0, updated: int = 0, removed: int = 0, refused: int = 0
    ) -> None:
        """Log one full-history comparison with Toggl (see main._check_history_if_due)."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO history_checks (checked_at, complete, added, updated, removed, refused) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (datetime.now(tz=UTC).isoformat(), int(complete), added, updated, removed, refused),
            )

    def history_checks_since(self, since: datetime) -> list[dict]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM history_checks WHERE checked_at >= ? ORDER BY checked_at",
                (since.astimezone(UTC).isoformat(),),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def set_duration(self, entry_id: int, duration_secs: int) -> None:
        """Overwrite one archived entry's duration (after editing it in Toggl)."""
        with self._connect() as conn:
            conn.execute("UPDATE time_entries SET duration_secs = ? WHERE id = ?", (duration_secs, entry_id))

    def schema_version(self) -> int:
        """The version the last complete full history check filled the archive to
        (1 before versions were recorded)."""
        return int(self.get_meta(SCHEMA_VERSION_KEY) or 1)

    def is_on_cooldown(self, alert_type: str, project_id: int, cooldown_days: int) -> bool:
        """Return True if an alert of this type was sent for this project within cooldown_days."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_alerted FROM alert_cooldowns WHERE alert_type=? AND project_id=?",
                (alert_type, project_id),
            ).fetchone()
        if row is None:
            return False
        last = datetime.fromisoformat(row[0])
        # last_alerted is stored as UTC ISO string; compare against UTC now
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        return (datetime.now(tz=UTC) - last).days < cooldown_days

    def mark_alerted(self, alert_type: str, project_ids: list[int]) -> None:
        """Record that alerts were sent for these projects right now."""
        now = datetime.now(tz=UTC).isoformat()
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO alert_cooldowns (alert_type, project_id, last_alerted) VALUES (?,?,?)",
                [(alert_type, pid, now) for pid in project_ids],
            )

    def ping(self) -> None:
        """Verify the DB is reachable. Raises sqlite3.OperationalError on failure."""
        with self._connect() as conn:
            conn.execute("SELECT 1")

    def get_daily_totals(self) -> list[dict]:
        """Return per-day totals across all projects.

        Returns a list of dicts sorted by day:
            [{"date": "2026-04-01", "total": 3.5, "by_project": {"123456789": 2.5, ...}}, ...]
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT substr(start_iso, 1, 10) AS day,
                       project_id,
                       ROUND(SUM(duration_secs) / 3600.0, 4) AS hours
                FROM live_entries
                GROUP BY day, project_id
                ORDER BY day
                """
            ).fetchall()

        # Group by day
        days: dict[str, dict] = {}
        for row in rows:
            day = row["day"]
            pid = str(row["project_id"])
            hrs = row["hours"]
            if day not in days:
                days[day] = {"date": day, "total": 0.0, "by_project": {}}
            days[day]["by_project"][pid] = hrs
            days[day]["total"] = round(days[day]["total"] + hrs, 4)

        return sorted(days.values(), key=lambda x: x["date"])

    def get_hourofday_totals(self) -> list[dict]:
        """Return per-(weekday, hour) totals from the archive, in each entry's own offset.

        Returns a list of dicts sorted by (dow, hour):
            [{"dow": 0, "hour": 8, "hours": 5.2}, ...]
        where dow=0 is Monday, dow=6 is Sunday.
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT start_iso, duration_secs FROM live_entries ORDER BY start_iso").fetchall()

        buckets: dict[tuple[int, int], float] = {}
        for row in rows:
            try:
                dt = parse_iso(row["start_iso"])
            except ValueError:
                continue
            dow = dt.weekday()  # 0=Mon..6=Sun
            hour = dt.hour
            key = (dow, hour)
            buckets[key] = buckets.get(key, 0.0) + max(row["duration_secs"], 0) / 3600.0

        return [{"dow": dow, "hour": hour, "hours": round(hrs, 4)} for (dow, hour), hrs in sorted(buckets.items())]

    def get_last_entry_time(self) -> str | None:
        """Return the start_iso of the most recently started entry, or None."""
        with self._connect() as conn:
            row = conn.execute("SELECT start_iso FROM live_entries ORDER BY start_iso DESC LIMIT 1").fetchone()
        return row[0] if row else None

    def get_earliest_entry_time(self) -> str | None:
        """Return the start_iso of the earliest archived entry, or None."""
        with self._connect() as conn:
            row = conn.execute("SELECT start_iso FROM live_entries ORDER BY start_iso ASC LIMIT 1").fetchone()
        return row[0] if row else None


def date_range_for_granularity(granularity: str, now: date | None = None) -> tuple[str, str]:
    """Return (start_date, end_date) strings for the data window of each granularity."""
    today = now or local_today()
    if granularity == "daily":
        start = today - timedelta(days=90)
    elif granularity == "weekly":
        start = today - timedelta(weeks=26)
    elif granularity == "monthly":
        start = today - timedelta(days=24 * 30)
    elif granularity == "yearly":
        start = today.replace(year=today.year - 5)
    else:
        raise ValueError(f"Unknown granularity: {granularity!r}")
    return start.strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def match_descriptions(query: str, descriptions: Iterable[str]) -> list[str]:
    """Descriptions matching query, ignoring case, emoji and punctuation, so
    "morning yoga" (or just "yoga") finds "🧘 Morning yoga!".
    A description equal to the query that way wins over ones merely containing it."""
    needle = _words(query)
    candidates = set(descriptions)
    exact = sorted(d for d in candidates if _words(d) == needle)
    return exact or sorted(d for d in candidates if needle in _words(d))


def _json_env(name: str) -> object:
    """The parsed JSON of environment variable `name`: None when it is unset, or
    (with a warning) not JSON."""
    raw = os.environ.get(name, "")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Invalid %s value, ignoring.", name)
        return None


def number_map_env(name: str) -> dict[str, float]:
    """A JSON object env var such as TOGGL_WEEKLY_TARGETS as {key: number};
    {} when it is unset or invalid."""
    data = _json_env(name)
    if data is None:
        return {}
    if isinstance(data, dict):
        try:
            return {str(k): float(v) for k, v in data.items()}
        except ValueError, TypeError:
            pass
    logger.warning("Invalid %s value, ignoring.", name)
    return {}


def ignored_tag_ids(tags: list[dict]) -> set[int]:
    """Ids of the tags TOGGL_IGNORED_TAGS names: a JSON list of tag names, with
    shell-style wildcards for whole families ("from: *" for the tags a trip
    automation creates for each address). Case is ignored."""
    data = _json_env("TOGGL_IGNORED_TAGS")
    if data is None:
        return set()
    if not isinstance(data, list):
        logger.warning("Invalid TOGGL_IGNORED_TAGS value, ignoring.")
        return set()
    patterns = [str(p).casefold() for p in data]
    return {t["id"] for t in tags if any(fnmatch.fnmatchcase(t["name"].casefold(), p) for p in patterns)}


def load_ignored_descriptions() -> set[str]:
    """TOGGL_IGNORED_DESCRIPTIONS: a JSON list of descriptions never to treat as recurring."""
    data = _json_env("TOGGL_IGNORED_DESCRIPTIONS")
    if isinstance(data, list):
        return {str(d) for d in data}
    if data is not None:
        logger.warning("Invalid TOGGL_IGNORED_DESCRIPTIONS value, ignoring.")
    return set()


# (weeks, min_weeks): a description is recurring if it shows up in at least
# min_weeks distinct ISO weeks of the last `weeks`. The 8-week window is the
# current routine (what lapse nudges watch, so a habit that's really been
# dropped stops nudging after about a month); reports add the 26-week window
# so a routine that recently lapsed keeps showing its decline.
CURRENT_ROUTINE = ((8, 4),)
REPORT_ROUTINES = ((8, 4), (26, 13))


def recurring_descriptions(
    entries: list[dict], today: date, windows: tuple[tuple[int, int], ...] = CURRENT_ROUTINE
) -> list[str]:
    """Descriptions that recur in any of the given windows ending today, most frequent
    (over the last 8 weeks) first. Entries need description/start/duration; empty
    descriptions and TOGGL_IGNORED_DESCRIPTIONS are skipped."""
    ignored = load_ignored_descriptions()
    recurring: set[str] = set()
    for weeks, min_weeks in windows:
        since = today - timedelta(weeks=weeks)
        seen: dict[str, set[tuple[int, int]]] = {}
        for entry in entries:
            description = entry.get("description") or ""
            entry_date = entry_day(entry)
            if description and description not in ignored and since < entry_date <= today:
                seen.setdefault(description, set()).add(entry_date.isocalendar()[:2])
        recurring |= {d for d, w in seen.items() if len(w) >= min_weeks}

    recent_since = today - timedelta(weeks=8)
    recent_counts = dict.fromkeys(recurring, 0)
    for entry in entries:
        if entry.get("description") in recent_counts and entry_day(entry) > recent_since:
            recent_counts[entry["description"]] += 1
    return sorted(recurring, key=lambda d: (-recent_counts[d], d))


def session_stats(entries: list[dict]) -> dict:
    """Per-entry ("session") stats for a list of archived entries.

    Each time entry counts as one session; zero-length entries are ignored.
    Returns {"count": 0} when there's nothing to summarise, otherwise count,
    total/avg/median/min/max in seconds (ints).
    """
    durations = [e["duration"] for e in entries if e.get("duration", 0) > 0]
    if not durations:
        return {"count": 0}
    return {
        "count": len(durations),
        "total_secs": sum(durations),
        "avg_secs": round(sum(durations) / len(durations)),
        "median_secs": round(statistics.median(durations)),
        "min_secs": min(durations),
        "max_secs": max(durations),
    }


def visit_stats(entries: list[dict]) -> dict:
    """session_stats over visits instead of entries: a visit is the summed duration
    of the given entries on one local day, so a timer split into several entries
    (or stopped and restarted by mistake) still counts once at its full length."""
    totals: dict[date, int] = {}
    for entry in entries:
        if entry.get("duration", 0) > 0:
            day = entry_day(entry)
            totals[day] = totals.get(day, 0) + entry["duration"]
    return session_stats([{"duration": total} for total in totals.values()])


def visit_span_stats(entries: list[dict]) -> dict:
    """session_stats over visits measured end to end: a visit runs from the first
    of the given entries to start on one local day to the last one to stop, gaps
    included. For a stay that is tracked only at its edges, like the gym
    preparation before and after a workout whose own entry carries another title."""
    spans: dict[date, tuple[datetime, datetime]] = {}
    for entry in entries:
        if entry.get("duration", 0) <= 0:
            continue
        start = parse_iso(entry["start"])
        stop = start + timedelta(seconds=entry["duration"])
        day = entry_day(entry)
        first, last = spans.get(day, (start, stop))
        spans[day] = (min(first, start), max(last, stop))
    return session_stats([{"duration": int((last - first).total_seconds())} for first, last in spans.values()])


# How soon after a visit's last entry the leaving edge must start: a drive hours later is another trip.
VISIT_EDGE_GAP = timedelta(minutes=30)


def visit_edge_stats(entries: list[dict], edges: list[dict], gap: timedelta = VISIT_EDGE_GAP) -> dict:
    """session_stats over visits bounded by other entries: on each local day with
    the given entries, a visit runs from the stop of the last `edges` entry that
    started before the first of them (arriving) to the start of the first `edges`
    entry after the last of them (leaving). For the gym, the edges are the drives:
    the visit runs from parking to driving off, the final shower included, and it
    still counts in full when the first or last entry was not tracked. The leaving
    edge must start within `gap` of the last entry's stop; days without both
    edges are left out. "final" holds the same stats for the last given entry of
    each counted visit (the gym: the shower and changing before leaving)."""
    days: dict[date, tuple[datetime, datetime, datetime]] = {}
    finals: dict[date, tuple[datetime, int]] = {}
    for entry in entries:
        if entry.get("duration", 0) <= 0:
            continue
        start = parse_iso(entry["start"])
        stop = start + timedelta(seconds=entry["duration"])
        day = entry_day(entry)
        first, last_start, last_stop = days.get(day, (start, start, stop))
        days[day] = (min(first, start), max(last_start, start), max(last_stop, stop))
        if day not in finals or start >= finals[day][0]:
            finals[day] = (start, entry["duration"])
    trips: dict[date, list[tuple[datetime, datetime]]] = {}
    for edge in edges:
        if edge.get("duration", 0) > 0:
            start = parse_iso(edge["start"])
            trips.setdefault(entry_day(edge), []).append((start, start + timedelta(seconds=edge["duration"])))
    visits, final = [], []
    for day, (first, last_start, last_stop) in days.items():
        day_trips = sorted(trips.get(day, []))
        arrived = [stop for start, stop in day_trips if start < first]
        leaving = [start for start, _ in day_trips if last_start < start <= last_stop + gap]
        if arrived and leaving and leaving[0] > arrived[-1]:
            visits.append({"duration": int((leaving[0] - arrived[-1]).total_seconds())})
            final.append({"duration": finals[day][1]})
    return {**session_stats(visits), "final": session_stats(final)}


def format_duration(seconds: int) -> str:
    """Format seconds as "1h 05m" (or "45m" under an hour)."""
    hours, minutes = divmod(round(seconds / 60), 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


_SPARK_BARS = "▁▂▃▄▅▆▇█"


def sparkline(values: list[float]) -> str:
    """Unicode bar chart scaled to the largest value; only zeros get the lowest bar."""
    peak = max(values, default=0)
    if peak <= 0:
        return _SPARK_BARS[0] * len(values)
    return "".join(_SPARK_BARS[0 if v <= 0 else max(1, round(v / peak * 7))] for v in values)

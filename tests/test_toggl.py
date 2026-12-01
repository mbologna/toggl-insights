"""Unit tests for toggl_insights.toggl's Reports API fetch, pagination, and retry/backoff behavior."""

import sqlite3
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock, patch

import pytest
import requests

from toggl_insights.toggl import (
    NO_PROJECT_ID,
    NO_TAG_ID,
    RATE_LIMIT_MAX_RETRIES,
    RATE_LIMIT_RETRY_BUFFER_SECONDS,
    RATE_LIMIT_RETRY_DELAY_SECONDS,
    REPORT_ROUTINES,
    TogglArchive,
    TogglReportsClient,
    entry_day,
    format_duration,
    ignored_tag_ids,
    load_ignored_descriptions,
    local_today,
    match_descriptions,
    number_map_env,
    parse_iso,
    recurring_descriptions,
    row_of,
    session_stats,
    sparkline,
    visit_stats,
)


def _http_error(status_code: int, headers: dict | None = None) -> requests.exceptions.HTTPError:
    response = Mock()
    response.status_code = status_code
    response.headers = headers or {}
    return requests.exceptions.HTTPError(response=response)


def _reports_response(rows: list[dict], next_headers: dict | None = None) -> Mock:
    resp = Mock()
    resp.json.return_value = rows
    resp.headers = next_headers or {}
    return resp


def _row(project_id: int, entries: list[dict]) -> dict:
    return {"project_id": project_id, "time_entries": entries}


class TestFetchChunkRetry:
    """Test TogglReportsClient._fetch_chunk() / _fetch_reports_page()'s 402 retry/backoff."""

    def _make_client(self) -> TogglReportsClient:
        return TogglReportsClient("token", 123)

    def test_success_flattens_entries(self):
        client = self._make_client()
        rows = [
            _row(456, [{"id": 1, "start": "2026-01-01T10:00:00Z", "stop": "2026-01-01T11:00:00Z", "seconds": 3600}])
        ]

        with patch("requests.post", return_value=_reports_response(rows)):
            result, complete = client._fetch_chunk("2026-01-01", "2026-01-31")

        assert complete
        assert result == [
            {
                "id": 1,
                "project_id": 456,
                "description": "",
                "task_id": None,
                "billable": False,
                "tag_ids": [],
                "start": "2026-01-01T10:00:00Z",
                "stop": "2026-01-01T11:00:00Z",
                "duration": 3600,
            }
        ]

    def test_copies_tags_task_and_billable_from_the_row(self):
        client = self._make_client()
        row = {
            **_row(None, [{"id": 1, "start": "2026-01-01T10:00:00Z", "stop": "2026-01-01T11:00:00Z", "seconds": 60}]),
            "tag_ids": [5, 3],
            "task_id": 9,
            "billable": True,
        }
        with patch("requests.post", return_value=_reports_response([row])):
            ((entry,), _) = client._fetch_chunk("2026-01-01", "2026-01-31")
        assert (entry["project_id"], entry["tag_ids"], entry["task_id"], entry["billable"]) == (None, [3, 5], 9, True)

    def test_splits_a_range_that_does_not_fit_one_page(self):
        """The API's next-page cursor skips entries, so a truncated range is split in half instead."""
        client = self._make_client()
        truncated = _reports_response(
            [_row(456, [{"id": 9, "start": "2026-01-01T10:00:00Z", "stop": "2026-01-01T11:00:00Z", "seconds": 3600}])],
            {"x-next-id": "2", "x-next-row-number": "2", "x-next-timestamp": "1700000000"},
        )
        first_half = _reports_response(
            [_row(456, [{"id": 1, "start": "2026-01-02T10:00:00Z", "stop": "2026-01-02T11:00:00Z", "seconds": 3600}])]
        )
        second_half = _reports_response(
            [_row(456, [{"id": 2, "start": "2026-01-20T10:00:00Z", "stop": "2026-01-20T11:00:00Z", "seconds": 3600}])]
        )

        with patch("requests.post", side_effect=[truncated, first_half, second_half]) as mock_post:
            result, complete = client._fetch_chunk("2026-01-01", "2026-01-31")

        # the truncated page's entries are not used: each half re-fetches its own
        assert [e["id"] for e in result] == [1, 2]
        assert complete
        bodies = [c.kwargs["json"] for c in mock_post.call_args_list]
        assert [(b["start_date"], b["end_date"]) for b in bodies] == [
            ("2026-01-01", "2026-01-31"),
            ("2026-01-01", "2026-01-16"),
            ("2026-01-17", "2026-01-31"),
        ]
        assert all("first_id" not in b for b in bodies)

    def test_range_too_short_to_split_is_incomplete(self):
        client = self._make_client()
        truncated = _reports_response([], {"x-next-id": "2", "x-next-row-number": "2", "x-next-timestamp": "1"})
        with patch("requests.post", return_value=truncated):
            _, complete = client._fetch_chunk("2026-01-01", "2026-01-03")
        assert not complete

    def test_402_retries_then_gives_up_returning_empty(self):
        """Persistent 402s are retried with backoff, then return [] rather than raising."""
        client = self._make_client()
        http_error = _http_error(402, headers={})

        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status.side_effect = http_error
            with patch("time.sleep") as mock_sleep:
                result, complete = client._fetch_chunk("2026-01-01", "2026-01-31")

        assert result == []
        assert not complete
        assert mock_post.call_count == RATE_LIMIT_MAX_RETRIES + 1
        assert mock_sleep.call_count == RATE_LIMIT_MAX_RETRIES

    def test_402_then_recovers(self):
        """A transient 402 followed by success returns the fetched entries."""
        client = self._make_client()
        http_error = _http_error(402, headers={})

        rate_limited_response = Mock()
        rate_limited_response.raise_for_status.side_effect = http_error
        success_response = _reports_response(
            [_row(456, [{"id": 42, "start": "2026-01-01T10:00:00Z", "stop": None, "seconds": 0}])]
        )

        with patch("requests.post", side_effect=[rate_limited_response, success_response]):
            with patch("time.sleep") as mock_sleep:
                result, complete = client._fetch_chunk("2026-01-01", "2026-01-31")

        assert [e["id"] for e in result] == [42]
        assert complete
        mock_sleep.assert_called_once_with(RATE_LIMIT_RETRY_DELAY_SECONDS)

    def test_402_honors_toggl_quota_reset_header(self):
        """When Toggl sends X-Toggl-Quota-Resets-In, wait that long instead of the fixed delay."""
        client = self._make_client()
        http_error = _http_error(402, headers={"x-toggl-quota-resets-in": "120"})

        rate_limited_response = Mock()
        rate_limited_response.raise_for_status.side_effect = http_error
        success_response = _reports_response([])

        with patch("requests.post", side_effect=[rate_limited_response, success_response]):
            with patch("time.sleep") as mock_sleep:
                result, complete = client._fetch_chunk("2026-01-01", "2026-01-31")

        assert result == []
        assert complete
        mock_sleep.assert_called_once_with(120 + RATE_LIMIT_RETRY_BUFFER_SECONDS)

    def test_non_402_http_error_returns_empty_without_retry(self):
        """A non-rate-limit HTTP error (e.g. 500) fails fast, no retry."""
        client = self._make_client()
        http_error = _http_error(500)

        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status.side_effect = http_error
            with patch("time.sleep") as mock_sleep:
                result, complete = client._fetch_chunk("2026-01-01", "2026-01-31")

        assert result == []
        assert not complete
        assert mock_post.call_count == 1
        mock_sleep.assert_not_called()

    def test_connection_error_returns_empty_without_retry(self):
        """A non-HTTP request exception (e.g. connection error) fails fast, no retry."""
        client = self._make_client()

        with patch("requests.post", side_effect=requests.exceptions.ConnectionError("boom")):
            with patch("time.sleep") as mock_sleep:
                result, complete = client._fetch_chunk("2026-01-01", "2026-01-31")

        assert result == []
        assert not complete
        mock_sleep.assert_not_called()

    def test_failed_half_makes_the_range_incomplete(self):
        client = self._make_client()
        truncated = _reports_response([], {"x-next-id": "2", "x-next-row-number": "2", "x-next-timestamp": "1"})
        first_half = _reports_response(
            [_row(456, [{"id": 1, "start": "2026-01-02T10:00:00Z", "stop": "2026-01-02T11:00:00Z", "seconds": 3600}])]
        )
        failed = Mock()
        failed.raise_for_status.side_effect = _http_error(500)

        with patch("requests.post", side_effect=[truncated, first_half, failed]):
            result, complete = client._fetch_chunk("2026-01-01", "2026-01-31")

        assert [e["id"] for e in result] == [1]
        assert not complete


class TestFetchEntriesChunking:
    """Test TogglReportsClient._fetch_entries() splits wide ranges into <=366-day chunks."""

    def test_splits_multi_year_range_into_chunks(self):
        client = TogglReportsClient("token", 123)

        with patch.object(client, "_fetch_chunk", return_value=([], True)) as mock_chunk:
            client._fetch_entries("2015-01-01", "2026-01-01")

        # 11 years at 366-day chunks: at least a handful of calls, each span <=366 days
        assert mock_chunk.call_count >= 10
        for call in mock_chunk.call_args_list:
            start, end = call.args
            from datetime import date

            span_days = (date.fromisoformat(end) - date.fromisoformat(start)).days
            assert span_days <= 366

    def test_last_single_day_is_fetched_with_the_day_before(self):
        client = TogglReportsClient("token", 123)
        chunks = [([{"id": 1}], True), ([{"id": 1}, {"id": 2}], True)]
        with patch.object(client, "_fetch_chunk", side_effect=chunks) as mock_chunk:
            # 2026-01-01 + 366 days = 2027-01-02, leaving 2027-01-03 alone
            entries, complete = client._fetch_entries("2026-01-01", "2027-01-03")
        assert [c.args for c in mock_chunk.call_args_list] == [
            ("2026-01-01", "2027-01-02"),
            ("2027-01-02", "2027-01-03"),
        ]
        assert sorted(e["id"] for e in entries) == [1, 2]
        assert complete

    def test_incomplete_if_any_chunk_is(self):
        client = TogglReportsClient("token", 123)
        chunks = [([{"id": 1}], True), ([], False), ([{"id": 2}], True)]

        with patch.object(client, "_fetch_chunk", side_effect=chunks):
            entries, complete = client._fetch_entries("2024-01-01", "2026-12-31")

        assert [e["id"] for e in entries] == [1, 2]
        assert not complete


class TestTogglArchiveEarliestEntryTime:
    """Test TogglArchive.get_earliest_entry_time()."""

    def test_returns_none_when_empty(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        assert archive.get_earliest_entry_time() is None

    def test_returns_earliest_start_iso(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert(
            [
                {"id": 1, "project_id": 1, "start": "2026-03-01T10:00:00Z", "stop": "x", "duration": 60},
                {"id": 2, "project_id": 1, "start": "2025-01-01T10:00:00Z", "stop": "x", "duration": 60},
                {"id": 3, "project_id": 1, "start": "2026-06-01T10:00:00Z", "stop": "x", "duration": 60},
            ]
        )
        assert archive.get_earliest_entry_time() == "2025-01-01T10:00:00Z"


class TestDays:
    """Entry days and hours come from Toggl's own offsets; ALERT_TIMEZONE only decides today."""

    @pytest.fixture
    def tokyo_process(self, monkeypatch):
        monkeypatch.setenv("TZ", "Asia/Tokyo")
        time.tzset()
        yield
        monkeypatch.undo()
        time.tzset()

    def test_entry_day_keeps_the_timestamp_offset(self):
        assert entry_day({"start": "2026-06-22T23:30:00-02:00"}) == date(2026, 6, 22)

    def test_hour_of_day_ignores_the_process_timezone(self, tmp_path, tokyo_process):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert(
            [{"id": 1, "project_id": 1, "start": "2026-04-01T08:00:00+02:00", "stop": "x", "duration": 3600}]
        )
        assert archive.get_hourofday_totals() == [{"dow": 2, "hour": 8, "hours": 1.0}]

    def test_today_follows_alert_timezone(self, monkeypatch):
        late = datetime(2026, 6, 22, 23, 30, tzinfo=UTC)
        with patch("toggl_insights.toggl.datetime", wraps=datetime) as fake:
            fake.now.side_effect = lambda tz: late.astimezone(tz)
            monkeypatch.setenv("ALERT_TIMEZONE", "Europe/Rome")
            assert local_today() == date(2026, 6, 23)
            monkeypatch.delenv("ALERT_TIMEZONE")
            assert local_today() == date(2026, 6, 22)


class TestTogglArchiveDailyTotals:
    """Test TogglArchive.get_daily_totals(), which GROUP BYs
    substr(start_iso, 1, 10) — the query the idx_day_project expression
    index targets."""

    def test_groups_by_day_and_project(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert(
            [
                {"id": 1, "project_id": 1, "start": "2026-04-01T09:00:00Z", "stop": "x", "duration": 3600},
                {"id": 2, "project_id": 2, "start": "2026-04-01T14:00:00Z", "stop": "x", "duration": 1800},
                {"id": 3, "project_id": 1, "start": "2026-04-02T09:00:00Z", "stop": "x", "duration": 7200},
            ]
        )

        days = archive.get_daily_totals()

        assert days == [
            {"date": "2026-04-01", "total": 1.5, "by_project": {"1": 1.0, "2": 0.5}},
            {"date": "2026-04-02", "total": 2.0, "by_project": {"1": 2.0}},
        ]

    def test_uses_the_day_project_expression_index(self, tmp_path):
        """The GROUP BY day, project_id must resolve to idx_day_project
        (substr(start_iso, 1, 10), project_id) rather than a full table scan
        — confirms the index actually matches the query, not just that it
        exists."""
        archive = TogglArchive(str(tmp_path / "toggl.db"))

        with closing(sqlite3.connect(archive.db_path)) as conn, conn:
            plan = conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT substr(start_iso, 1, 10) AS day, project_id, SUM(duration_secs)
                FROM time_entries
                GROUP BY day, project_id
                ORDER BY day
                """
            ).fetchall()

        plan_text = " ".join(str(row) for row in plan)
        assert "idx_day_project" in plan_text


class TestFetchDescription:
    """The Reports API carries description at row level; it must reach every flattened entry."""

    def test_row_description_is_copied_to_entries(self):
        client = TogglReportsClient("token", 123)
        rows = [
            {
                "project_id": 456,
                "description": "Yoga",
                "time_entries": [
                    {"id": 1, "start": "2026-01-01T10:00:00Z", "stop": "2026-01-01T11:00:00Z", "seconds": 3600},
                    {"id": 2, "start": "2026-01-02T10:00:00Z", "stop": "2026-01-02T11:00:00Z", "seconds": 3600},
                ],
            }
        ]

        with patch("requests.post", return_value=_reports_response(rows)):
            result, complete = client._fetch_chunk("2026-01-01", "2026-01-31")

        assert [e["description"] for e in result] == ["Yoga", "Yoga"]


class TestTogglArchiveSchema:
    """The in-place migrations, entry fields and catalogs."""

    def test_migrates_a_first_version_db(self, tmp_path):
        db_path = str(tmp_path / "toggl.db")
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                "CREATE TABLE time_entries (id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, "
                "start_iso TEXT NOT NULL, duration_secs INTEGER NOT NULL)"
            )
            conn.execute("INSERT INTO time_entries VALUES (1, 1, '2026-01-01T10:00:00Z', 3600)")

        archive = TogglArchive(db_path)

        assert archive.schema_version() == 1
        assert archive.get_entries(1) == [{"start": "2026-01-01T10:00:00Z", "duration": 3600}]
        assert archive.rows_by_id() == {1: (1, "2026-01-01T10:00:00Z", 3600, None, None, 0, "[]")}
        assert [e["deleted_at"] for e in archive.entries(include_deleted=True)] == [None]

    def test_upsert_stores_every_field(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        entry = {
            "id": 1,
            "project_id": None,
            "description": "Yoga",
            "task_id": 4,
            "billable": True,
            "tag_ids": [9, 2],
            "start": "2026-01-01T10:00:00Z",
            "stop": "x",
            "duration": 3600,
        }
        archive.upsert([entry])
        assert (
            archive.rows_by_id() == {1: row_of(entry)} == {1: (0, "2026-01-01T10:00:00Z", 3600, "Yoga", 4, 1, "[2, 9]")}
        )
        assert archive.get_description_entries("Yoga") == [{"start": "2026-01-01T10:00:00Z", "duration": 3600}]

    def test_catalogs(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert_catalogs(
            {
                "projects": [
                    {"id": 2, "name": "beta", "color": "#2", "active": True, "client_id": 7},
                    {"id": 1, "name": "Alpha", "color": "#1", "active": True},
                    {"id": 3, "name": "Archived", "color": "#3", "active": False},
                ],
                "tags": [{"id": 5, "name": "Outdoors"}],
                "clients": [{"id": 7, "name": "Acme"}],
            }
        )
        assert [p["name"] for p in archive.get_projects()] == ["Alpha", "beta"]
        assert archive.get_tags() == [{"id": 5, "name": "Outdoors"}]

        archive.upsert([{"id": 1, "project_id": None, "start": "2026-01-01T10:00:00Z", "stop": "x", "duration": 60}])
        assert archive.get_projects()[-1] == {"id": NO_PROJECT_ID, "name": "No project", "color": ""}

    def test_unknown_catalog_ids(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        assert archive.unknown_catalog_ids([]) == {("projects", 0)}
        archive.upsert_catalogs({"projects": [{"id": 1, "name": "A"}], "tags": [{"id": 5, "name": "T"}]})
        entries = [{"project_id": 1, "tag_ids": [5]}, {"project_id": None}, {"project_id": 2, "tag_ids": [5, 6]}]
        assert archive.unknown_catalog_ids(entries) == {("project", 2), ("tag", 6)}


class TestGetTagEntries:
    def test_by_tag_with_untagged_and_double_counting(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        base = {"project_id": 1, "stop": "x", "duration": 60}
        archive.upsert(
            [
                {**base, "id": 1, "start": "2026-01-01T10:00:00Z", "tag_ids": [5, 6]},
                {**base, "id": 2, "start": "2026-01-02T10:00:00Z", "tag_ids": [5]},
                {**base, "id": 3, "start": "2026-01-03T10:00:00Z"},
            ]
        )
        assert archive.get_tag_entries() == {
            5: [{"start": "2026-01-01T10:00:00Z", "duration": 60}, {"start": "2026-01-02T10:00:00Z", "duration": 60}],
            6: [{"start": "2026-01-01T10:00:00Z", "duration": 60}],
            NO_TAG_ID: [{"start": "2026-01-03T10:00:00Z", "duration": 60}],
        }


class TestIgnoredTags:
    TAGS = [{"id": 1, "name": "gym"}, {"id": 2, "name": "from: Via Roma, Bergamo"}, {"id": 3, "name": "To: 45.1,9.2"}]

    def test_wildcards_and_case(self, monkeypatch):
        monkeypatch.setenv("TOGGL_IGNORED_TAGS", '["from: *", "to: *"]')
        assert ignored_tag_ids(self.TAGS) == {2, 3}

    def test_unset_or_invalid(self, monkeypatch):
        monkeypatch.delenv("TOGGL_IGNORED_TAGS", raising=False)
        assert ignored_tag_ids(self.TAGS) == set()
        monkeypatch.setenv("TOGGL_IGNORED_TAGS", '"gym"')
        assert ignored_tag_ids(self.TAGS) == set()

    def test_entries_left_with_no_tag_are_untagged(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        base = {"project_id": 1, "stop": "x", "duration": 60}
        archive.upsert(
            [
                {**base, "id": 1, "start": "2026-01-01T10:00:00Z", "tag_ids": [1, 2]},
                {**base, "id": 2, "start": "2026-01-02T10:00:00Z", "tag_ids": [2]},
            ]
        )
        assert archive.get_tag_entries(ignored={2}) == {
            1: [{"start": "2026-01-01T10:00:00Z", "duration": 60}],
            NO_TAG_ID: [{"start": "2026-01-02T10:00:00Z", "duration": 60}],
        }


class TestGetCatalogs:
    @staticmethod
    def _response(items: list[dict]) -> Mock:
        response = Mock()
        response.json.return_value = items
        return response

    def test_keeps_this_workspace_only(self):
        client = TogglReportsClient("token", 123)
        responses = {
            "projects": [{"id": 1, "workspace_id": 123}, {"id": 2, "workspace_id": 999}],
            "tags": [{"id": 5, "workspace_id": 123}],
            "clients": [{"id": 7, "wid": 123}, {"id": 8, "wid": 999}],
        }
        with patch(
            "requests.get", side_effect=lambda url, **kw: self._response(responses[url.rsplit("/", 1)[1]])
        ) as get:
            catalogs = client.get_catalogs()
        assert catalogs == {
            "projects": [{"id": 1, "workspace_id": 123}],
            "tags": [{"id": 5, "workspace_id": 123}],
            "clients": [{"id": 7, "wid": 123}],
        }
        assert get.call_args_list[0].kwargs["params"] == {"include_archived": "true"}

    def test_none_when_one_fails(self):
        client = TogglReportsClient("token", 123)
        with patch("requests.get", side_effect=requests.exceptions.ConnectionError("down")):
            assert client.get_catalogs() is None


class TestSessionStats:
    def test_empty(self):
        assert session_stats([]) == {"count": 0}

    def test_ignores_zero_length_entries(self):
        assert session_stats([{"duration": 0}]) == {"count": 0}

    def test_stats(self):
        entries = [{"duration": 3600}, {"duration": 1800}, {"duration": 5400}, {"duration": 0}]
        assert session_stats(entries) == {
            "count": 3,
            "total_secs": 10800,
            "avg_secs": 3600,
            "median_secs": 3600,
            "min_secs": 1800,
            "max_secs": 5400,
        }


class TestMatchDescriptions:
    TITLES = ["🧘 Morning yoga + stretch", "🧘 Morning yoga", "Spanish"]

    def test_ignores_emoji_punctuation_and_case(self):
        assert match_descriptions("MORNING yoga stretch", self.TITLES) == ["🧘 Morning yoga + stretch"]

    def test_exact_title_wins_over_titles_containing_it(self):
        assert match_descriptions("morning yoga", self.TITLES) == ["🧘 Morning yoga"]

    def test_part_of_a_title(self):
        assert match_descriptions("yoga", self.TITLES) == ["🧘 Morning yoga", "🧘 Morning yoga + stretch"]
        assert match_descriptions("stretch", self.TITLES) == ["🧘 Morning yoga + stretch"]

    def test_no_match(self):
        assert match_descriptions("running", self.TITLES) == []


class TestVisitStats:
    def test_sums_same_day_entries_into_one_visit(self):
        entries = [
            {"start": "2026-06-01T18:00:00+02:00", "duration": 3000},
            {"start": "2026-06-01T19:00:00+02:00", "duration": 600},
            {"start": "2026-06-03T18:00:00+02:00", "duration": 3300},
        ]
        stats = visit_stats(entries)
        assert stats["count"] == 2
        assert stats["max_secs"] == 3600
        assert stats["min_secs"] == 3300

    def test_groups_by_local_day_not_utc(self):
        # 00:30 local on the 2nd is still the 1st in UTC
        entries = [
            {"start": "2026-06-01T22:00:00+02:00", "duration": 600},
            {"start": "2026-06-02T00:30:00+02:00", "duration": 600},
        ]
        assert visit_stats(entries)["count"] == 2

    def test_ignores_zero_length_entries(self):
        assert visit_stats([{"start": "2026-06-01T10:00:00Z", "duration": 0}]) == {"count": 0}


class TestFormatDuration:
    def test_under_an_hour(self):
        assert format_duration(45 * 60) == "45m"

    def test_hours_and_minutes(self):
        assert format_duration(3600 + 5 * 60) == "1h 05m"

    def test_rounds_to_nearest_minute(self):
        assert format_duration(3599) == "1h 00m"


class TestLoadIgnoredDescriptions:
    def test_missing(self, monkeypatch):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        assert load_ignored_descriptions() == set()

    def test_valid_list(self, monkeypatch):
        monkeypatch.setenv("TOGGL_IGNORED_DESCRIPTIONS", '["Chores", "Inbox"]')
        assert load_ignored_descriptions() == {"Chores", "Inbox"}

    def test_invalid(self, monkeypatch):
        monkeypatch.setenv("TOGGL_IGNORED_DESCRIPTIONS", "Chores")
        assert load_ignored_descriptions() == set()


class TestNumberMapEnv:
    def test_valid(self, monkeypatch):
        monkeypatch.setenv("TREND_ALERT_THRESHOLDS", '{"123": 0.15, "456": 1}')
        assert number_map_env("TREND_ALERT_THRESHOLDS") == {"123": 0.15, "456": 1.0}

    def test_missing(self, monkeypatch):
        monkeypatch.delenv("TREND_ALERT_THRESHOLDS", raising=False)
        assert number_map_env("TREND_ALERT_THRESHOLDS") == {}

    def test_not_json(self, monkeypatch):
        monkeypatch.setenv("TREND_ALERT_THRESHOLDS", "not-json")
        assert number_map_env("TREND_ALERT_THRESHOLDS") == {}

    def test_not_an_object(self, monkeypatch):
        monkeypatch.setenv("TREND_ALERT_THRESHOLDS", "[1, 2]")
        assert number_map_env("TREND_ALERT_THRESHOLDS") == {}

    def test_not_numbers(self, monkeypatch):
        monkeypatch.setenv("TREND_ALERT_THRESHOLDS", '{"123": "lots"}')
        assert number_map_env("TREND_ALERT_THRESHOLDS") == {}


class TestParseIso:
    def test_z_suffix_is_utc(self):
        assert parse_iso("2026-06-22T23:30:00Z").isoformat() == "2026-06-22T23:30:00+00:00"

    def test_keeps_offset(self):
        assert parse_iso("2026-06-22T08:00:00+02:00").utcoffset() == timedelta(hours=2)


def _described(description: str, days: list[str]) -> list[dict]:
    return [{"description": description, "start": f"{d}T10:00:00Z", "duration": 600} for d in days]


class TestRecurringDescriptions:
    _TODAY = date(2026, 6, 28)  # 8-week window: 3 May – 28 Jun

    def test_needs_half_the_weeks(self, monkeypatch):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        entries = (
            _described("Weekly", ["2026-05-05", "2026-05-12", "2026-05-19", "2026-05-26"])
            # many entries, but only in 3 distinct weeks
            + _described("Bursty", ["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-09", "2026-06-16"])
            + _described("Once", ["2026-06-20"])
        )
        assert recurring_descriptions(entries, self._TODAY) == ["Weekly"]

    def test_ordered_by_recent_frequency(self, monkeypatch):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        weeks = ["2026-05-05", "2026-05-12", "2026-05-19", "2026-05-26"]
        entries = _described("Less", weeks) + _described("More", weeks + ["2026-05-06", "2026-05-13"])
        assert recurring_descriptions(entries, self._TODAY) == ["More", "Less"]

    def test_report_window_keeps_recently_lapsed_routines(self, monkeypatch):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        # Weekly from January to mid-April, then stopped: out of the 8-week window
        lapsed = _described("Lapsed", [str(date(2026, 1, 6) + timedelta(weeks=w)) for w in range(15)])
        assert recurring_descriptions(lapsed, self._TODAY) == []
        assert recurring_descriptions(lapsed, self._TODAY, REPORT_ROUTINES) == ["Lapsed"]

    def test_skips_empty_and_ignored(self, monkeypatch):
        monkeypatch.setenv("TOGGL_IGNORED_DESCRIPTIONS", '["Chores"]')
        weeks = ["2026-05-05", "2026-05-12", "2026-05-19", "2026-05-26"]
        entries = _described("", weeks) + _described("Chores", weeks) + _described("Yoga", weeks)
        assert recurring_descriptions(entries, self._TODAY) == ["Yoga"]


class TestSparkline:
    def test_scales_to_peak(self):
        assert sparkline([0, 1, 2, 4, 8]) == "▁▂▃▅█"

    def test_all_zero(self):
        assert sparkline([0, 0, 0]) == "▁▁▁"

    def test_small_nonzero_is_distinguishable_from_zero(self):
        assert sparkline([0, 0.01, 10]) == "▁▂█"


class TestGetDescribedEntries:
    def test_filters_empty_zero_and_old(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert(
            [
                {
                    "id": 1,
                    "project_id": 1,
                    "description": "Yoga",
                    "start": "2026-06-01T10:00:00Z",
                    "stop": "x",
                    "duration": 60,
                },
                {
                    "id": 2,
                    "project_id": 1,
                    "description": "",
                    "start": "2026-06-02T10:00:00Z",
                    "stop": "x",
                    "duration": 60,
                },
                {
                    "id": 3,
                    "project_id": 1,
                    "description": "Yoga",
                    "start": "2026-04-01T10:00:00Z",
                    "stop": "x",
                    "duration": 60,
                },
                {
                    "id": 4,
                    "project_id": 1,
                    "description": "Yoga",
                    "start": "2026-06-03T10:00:00Z",
                    "stop": "x",
                    "duration": 0,
                },
            ]
        )
        assert archive.get_described_entries(since="2026-05-01") == [
            {"id": 1, "description": "Yoga", "start": "2026-06-01T10:00:00Z", "duration": 60}
        ]

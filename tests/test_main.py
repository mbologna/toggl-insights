"""Unit tests for toggl_insights.main's archive sync, daily history check and HTTP endpoints."""

import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import toggl_insights.main as main
from toggl_insights.toggl import LAST_SYNC_KEY, NO_PROJECT_ID, SCHEMA_VERSION_KEY, TogglArchive, TogglReportsClient

ROME = ZoneInfo("Europe/Rome")


def _entry(entry_id: int, start: str, description: str = "", duration: int = 60) -> dict:
    return {
        "id": entry_id,
        "project_id": 1,
        "description": description,
        "start": start,
        "stop": "x",
        "duration": duration,
    }


CATALOGS = {
    "projects": [{"id": 1, "name": "Project A", "color": "#4A90D9", "active": True}],
    "tags": [{"id": 7, "name": "Outdoors"}],
    "clients": [],
}


class TestCheckHistoryIfDue:
    """Test main._check_history_if_due(), the daily full-history comparison with Toggl."""

    NOW = datetime(2026, 10, 25, 4, 0, tzinfo=ROME)

    def _setup(self, tmp_path, monkeypatch, archived=(), fetched=(), complete=True):
        db_path = str(tmp_path / "toggl.db")
        monkeypatch.setattr(main, "_DB_PATH", db_path)
        monkeypatch.setattr(main, "_TOGGL_HISTORY_START_DATE", "2015-01-01")
        monkeypatch.setenv("ALERT_TIMEZONE", "Europe/Rome")
        archive = TogglArchive(db_path)
        archive.upsert(list(archived))
        archive.set_meta(SCHEMA_VERSION_KEY, str(TogglArchive.SCHEMA_VERSION))
        fake_client = Mock()
        fake_client.fetch_window.return_value = (list(fetched), complete)
        fake_client.get_catalogs.return_value = CATALOGS
        monkeypatch.setattr(main, "_get_client", lambda: fake_client)
        monkeypatch.setattr(main, "_unresolved_catalog_ids", set())
        return archive, fake_client

    def test_first_check_starts_from_the_configured_date(self, tmp_path, monkeypatch):
        archive, client = self._setup(tmp_path, monkeypatch, fetched=[_entry(1, "2016-02-01T10:00:00Z")])
        main._check_history_if_due(self.NOW)

        assert client.fetch_window.call_args.args == ("2015-01-01", "2026-10-25")
        assert archive.get_earliest_entry_time() == "2016-02-01T10:00:00Z"
        assert archive.get_meta(main._BACKFILL_FROM_KEY) == "2015-01-01"
        (check,) = archive.history_checks_since(self.NOW - timedelta(days=1))
        assert (check["complete"], check["added"]) == (1, 1)

    def test_once_per_local_day(self, tmp_path, monkeypatch):
        _, client = self._setup(tmp_path, monkeypatch, fetched=[_entry(1, "2016-02-01T10:00:00Z")])
        main._check_history_if_due(self.NOW)
        main._check_history_if_due(self.NOW + timedelta(hours=10))  # a restart later the same day
        assert client.fetch_window.call_count == 1

    def test_next_day_waits_for_the_night_hour(self, tmp_path, monkeypatch):
        _, client = self._setup(tmp_path, monkeypatch, fetched=[_entry(1, "2016-02-01T10:00:00Z")])
        with patch.object(main, "datetime", wraps=datetime) as fake_dt:
            fake_dt.now.return_value = self.NOW  # recorded as the last check
            main._check_history_if_due(self.NOW)
        main._check_history_if_due(datetime(2026, 10, 26, 2, 0, tzinfo=ROME))
        assert client.fetch_window.call_count == 1
        main._check_history_if_due(datetime(2026, 10, 26, 3, 0, tzinfo=ROME))
        assert client.fetch_window.call_count == 2

    def test_later_checks_start_the_day_before_the_earliest_entry(self, tmp_path, monkeypatch):
        archive, client = self._setup(tmp_path, monkeypatch, archived=[_entry(1, "2024-09-02T18:00:00+02:00")])
        archive.set_meta(main._BACKFILL_FROM_KEY, "2015-01-01")
        main._check_history_if_due(self.NOW)
        assert client.fetch_window.call_args.args == ("2024-09-01", "2026-10-25")

    def test_repairs_and_counts(self, tmp_path, monkeypatch):
        archived = [_entry(i, f"2025-0{i}-10T10:00:00+02:00") for i in range(1, 9)]
        archived[1]["start"] = "2025-02-10T08:00:00+00:00"  # old format, fixed by the fetch
        fetched = [_entry(i, f"2025-0{i}-10T10:00:00+02:00") for i in range(1, 8)]  # 8 deleted in Toggl
        fetched.append(_entry(20, "2025-09-10T10:00:00+02:00"))  # missing locally
        archive, _ = self._setup(tmp_path, monkeypatch, archived=archived, fetched=fetched)
        archive.set_meta(main._BACKFILL_FROM_KEY, "2015-01-01")

        main._check_history_if_due(self.NOW)

        (check,) = archive.history_checks_since(self.NOW - timedelta(days=1))
        assert {k: check[k] for k in ("added", "updated", "removed", "refused")} == {
            "added": 1,
            "updated": 1,
            "removed": 1,
            "refused": 0,
        }
        assert sorted(archive.rows_by_id()) == [1, 2, 3, 4, 5, 6, 7, 20]

    def test_incomplete_fetch_removes_nothing_and_retries(self, tmp_path, monkeypatch):
        archived = [_entry(1, "2025-01-10T10:00:00Z"), _entry(2, "2025-02-10T10:00:00Z")]
        archive, client = self._setup(
            tmp_path, monkeypatch, archived=archived, fetched=[_entry(3, "2025-03-10T10:00:00Z")], complete=False
        )
        main._check_history_if_due(self.NOW)
        main._check_history_if_due(self.NOW + timedelta(hours=1))

        assert client.fetch_window.call_count == 2
        assert sorted(archive.rows_by_id()) == [1, 2, 3]
        assert archive.get_meta(main._HISTORY_CHECKED_KEY) is None
        assert [c["complete"] for c in archive.history_checks_since(self.NOW - timedelta(days=1))] == [0, 0]

    def test_reruns_from_the_new_date_when_it_moves_earlier(self, tmp_path, monkeypatch):
        archive, client = self._setup(tmp_path, monkeypatch)
        archive.set_meta(main._BACKFILL_FROM_KEY, "2015-01-01")
        archive.set_meta(main._HISTORY_CHECKED_KEY, self.NOW.astimezone(main.UTC).isoformat())
        monkeypatch.setattr(main, "_TOGGL_HISTORY_START_DATE", "2010-01-01")
        main._check_history_if_due(self.NOW)
        assert client.fetch_window.call_args.args[0] == "2010-01-01"

    def test_an_older_schema_refetches_the_whole_history_once(self, tmp_path, monkeypatch):
        tagged = {**_entry(2, "2020-06-01T10:00:00Z", "Yoga"), "tag_ids": [7], "task_id": 9, "billable": True}
        no_project = {**_entry(3, "2021-06-01T10:00:00Z", "Errands"), "project_id": None}
        archive, client = self._setup(
            tmp_path, monkeypatch, archived=[_entry(2, "2020-06-01T10:00:00Z", "Yoga")], fetched=[tagged, no_project]
        )
        archive.set_meta(main._BACKFILL_FROM_KEY, "2015-01-01")
        archive.set_meta(main._HISTORY_CHECKED_KEY, self.NOW.astimezone(main.UTC).isoformat())
        archive.set_meta(SCHEMA_VERSION_KEY, "1")

        main._check_history_if_due(self.NOW)
        main._check_history_if_due(self.NOW + timedelta(hours=1))

        assert client.fetch_window.call_count == 1
        assert client.fetch_window.call_args.args[0] == "2015-01-01"
        assert archive.schema_version() == TogglArchive.SCHEMA_VERSION
        rows = archive.rows_by_id()
        assert rows[2][4:] == (9, 1, "[7]")
        assert rows[3][0] == NO_PROJECT_ID
        (check,) = archive.history_checks_since(self.NOW - timedelta(days=1))
        assert (check["added"], check["updated"]) == (1, 1)

    def test_an_older_schema_is_kept_after_an_incomplete_fetch(self, tmp_path, monkeypatch):
        archive, client = self._setup(tmp_path, monkeypatch, complete=False)
        archive.set_meta(SCHEMA_VERSION_KEY, "1")
        main._check_history_if_due(self.NOW)
        assert archive.schema_version() == 1
        client.get_catalogs.assert_not_called()

    def test_refreshes_the_catalogs(self, tmp_path, monkeypatch):
        archive, client = self._setup(tmp_path, monkeypatch, fetched=[_entry(1, "2016-02-01T10:00:00Z")])
        main._check_history_if_due(self.NOW)
        client.get_catalogs.assert_called_once()
        assert archive.get_tags() == [{"id": 7, "name": "Outdoors"}]


def _archived(entry_id: int, day: str) -> dict:
    return {"id": entry_id, "project_id": 1, "start": f"{day}T10:00:00+02:00", "stop": "x", "duration": 600}


class TestSyncArchiveOnce:
    """The hourly sync also drops archived entries that Toggl no longer returns."""

    def _sync(self, tmp_path, monkeypatch, archived: list[dict], fetched: list[dict], complete: bool = True):
        db_path = str(tmp_path / "toggl.db")
        monkeypatch.setattr(main, "_DB_PATH", db_path)
        archive = TogglArchive(db_path)
        archive.upsert(archived)
        fake_client = Mock()
        fake_client.fetch_window.return_value = (fetched, complete)
        fake_client.get_catalogs.return_value = CATALOGS
        monkeypatch.setattr(main, "_get_client", lambda: fake_client)
        monkeypatch.setattr(main, "_unresolved_catalog_ids", set())
        self.client = fake_client
        with patch.object(main, "date_range_for_granularity", return_value=("2026-07-26", "2026-10-24")):
            main._sync_archive_once()
        with closing(sqlite3.connect(db_path)) as conn, conn:
            return sorted(r[0] for r in conn.execute("SELECT id FROM live_entries"))

    def test_marks_entries_deleted_in_toggl_and_keeps_them(self, tmp_path, monkeypatch):
        kept = [_archived(i, "2026-10-01") for i in range(1, 11)]
        ids = self._sync(tmp_path, monkeypatch, [*kept, _archived(99, "2026-10-02")], kept)
        assert ids == list(range(1, 11))
        (gone,) = TogglArchive(main._DB_PATH).entries(include_deleted=True, ids=[99])
        assert gone["deleted_at"] is not None

    def test_an_entry_toggl_returns_again_is_live_again(self, tmp_path, monkeypatch):
        kept = [_archived(i, "2026-10-01") for i in range(1, 11)]
        self._sync(tmp_path, monkeypatch, [*kept, _archived(99, "2026-10-02")], kept)
        ids = self._sync(tmp_path, monkeypatch, [], [*kept, _archived(99, "2026-10-02")])
        assert 99 in ids

    def test_a_big_batch_is_marked_once_missing_for_a_day(self, tmp_path, monkeypatch):
        archived = [_archived(i, "2026-10-01") for i in range(1, 11)]
        # 3 of 10 missing: over 20%, so held at first...
        assert self._sync(tmp_path, monkeypatch, archived, archived[:7]) == list(range(1, 11))
        # ...and marked once they have been missing for _CONFIRM_MISSING_HOURS.
        later = main.datetime.now(tz=main.UTC) + timedelta(hours=main._CONFIRM_MISSING_HOURS + 1)
        with patch.object(main, "datetime", wraps=main.datetime) as fake:
            fake.now.return_value = later
            assert self._sync(tmp_path, monkeypatch, [], archived[:7]) == list(range(1, 8))

    def test_keeps_entries_outside_the_window_and_on_its_first_day(self, tmp_path, monkeypatch):
        kept = [_archived(i, "2026-10-01") for i in range(1, 11)]
        old = [_archived(50, "2025-01-01"), _archived(51, "2026-07-26")]
        ids = self._sync(tmp_path, monkeypatch, [*kept, *old], kept)
        assert ids == [*range(1, 11), 50, 51]

    def test_nothing_removed_after_an_incomplete_fetch(self, tmp_path, monkeypatch):
        archived = [_archived(i, "2026-10-01") for i in range(1, 11)]
        ids = self._sync(tmp_path, monkeypatch, archived, archived[:5], complete=False)
        assert ids == list(range(1, 11))

    def test_nothing_removed_after_an_empty_fetch(self, tmp_path, monkeypatch):
        archived = [_archived(i, "2026-10-01") for i in range(1, 11)]
        assert self._sync(tmp_path, monkeypatch, archived, []) == list(range(1, 11))

    def test_holds_a_large_share_of_the_window(self, tmp_path, monkeypatch):
        archived = [_archived(i, "2026-10-01") for i in range(1, 11)]
        ids = self._sync(tmp_path, monkeypatch, archived, archived[:7])
        assert ids == list(range(1, 11))

    def test_marks_sync_completed_even_when_incomplete(self, tmp_path, monkeypatch):
        monkeypatch.setattr(main, "_last_sync_completed_at", None)
        self._sync(tmp_path, monkeypatch, [], [], complete=False)
        assert main._last_sync_completed_at is not None

    def test_records_only_a_complete_sync(self, tmp_path, monkeypatch):
        self._sync(tmp_path, monkeypatch, [], [], complete=False)
        assert TogglArchive(main._DB_PATH).get_meta(LAST_SYNC_KEY) is None
        self._sync(tmp_path, monkeypatch, [], [])
        assert TogglArchive(main._DB_PATH).get_meta(LAST_SYNC_KEY) is not None

    def test_names_new_projects_and_tags_within_the_hour(self, tmp_path, monkeypatch):
        entry = {**_archived(1, "2026-10-01"), "project_id": 5, "tag_ids": [8]}
        self._sync(tmp_path, monkeypatch, [], [entry])
        self.client.get_catalogs.assert_called_once()
        # Still unknown after that refresh (deleted in Toggl): not asked again every hour.
        self.client.get_catalogs.reset_mock()
        with patch.object(main, "date_range_for_granularity", return_value=("2026-07-26", "2026-10-24")):
            main._sync_archive_once()
        self.client.get_catalogs.assert_not_called()

    def test_keeps_the_catalogs_when_their_fetch_fails(self, tmp_path, monkeypatch):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert_catalogs(CATALOGS)
        monkeypatch.setattr(main, "_DB_PATH", archive.db_path)
        fake_client = Mock()
        fake_client.get_catalogs.return_value = None
        monkeypatch.setattr(main, "_get_client", lambda: fake_client)
        main._refresh_catalogs(archive, [], force=True)
        assert archive.get_projects() == [{"id": 1, "name": "Project A", "color": "#4A90D9"}]

    def test_clears_the_cached_responses(self, tmp_path, monkeypatch):
        monkeypatch.setattr(main, "_responses", {"data": {"stale": True}})
        self._sync(tmp_path, monkeypatch, [], [])
        assert main._responses == {}


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A TestClient wired to an isolated, empty archive with module caches reset."""
    db_path = str(tmp_path / "toggl.db")
    monkeypatch.setattr(main, "_DB_PATH", db_path)
    monkeypatch.setattr(main, "_responses", {})
    monkeypatch.setattr(main, "_client", None)
    monkeypatch.setattr(main, "_last_sync_completed_at", None)
    monkeypatch.setattr(main, "_sync_started_at", None)
    return TestClient(main.app)


@pytest.fixture
def toggl_client(client, monkeypatch):
    """A real TogglReportsClient that is never asked to call Toggl, and the
    archive's catalogs seeded with one project."""
    TogglArchive(main._DB_PATH).upsert_catalogs(CATALOGS)
    fake = TogglReportsClient("fake-token", 123456)
    monkeypatch.setattr(main, "_get_client", lambda: fake)
    return fake


class TestHealth:
    def test_ok_when_db_reachable(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    def test_503_when_db_unreachable(self, client, monkeypatch, tmp_path):
        # A directory (not a file) can't be opened as a sqlite db.
        monkeypatch.setattr(main, "_DB_PATH", str(tmp_path))
        resp = client.get("/health")
        assert resp.status_code == 503

    def test_ok_before_the_first_sync_is_due(self, client, monkeypatch):
        monkeypatch.setattr(main, "_sync_started_at", main.time.monotonic())
        assert client.get("/health").status_code == 200

    def test_503_when_no_sync_ever_succeeded(self, client, monkeypatch):
        monkeypatch.setattr(main, "_sync_started_at", main.time.monotonic() - main._STALE_SYNC_AFTER_SECONDS - 1)
        assert client.get("/health").status_code == 503

    def test_startup_starts_the_sync_thread_once(self, monkeypatch):
        monkeypatch.setattr(main, "_sync_started_at", None)
        started = []
        monkeypatch.setattr(main.threading, "Thread", lambda **kw: Mock(start=lambda: started.append(kw["name"])))
        with TestClient(main.app), TestClient(main.app):
            pass
        assert started == ["toggl-sync"]

    def test_ok_when_sync_is_recent(self, client, monkeypatch):
        monkeypatch.setattr(main, "_last_sync_completed_at", main.time.monotonic())
        assert client.get("/health").status_code == 200

    def test_ok_while_a_history_check_holds_up_the_sync(self, client, monkeypatch):
        monkeypatch.setattr(main, "_last_sync_completed_at", 0.0)
        monkeypatch.setattr(main, "_history_check_running", True)
        assert client.get("/health").status_code == 200

    def test_503_when_sync_is_stale(self, client, monkeypatch):
        stale_at = main.time.monotonic() - main._STALE_SYNC_AFTER_SECONDS - 1
        monkeypatch.setattr(main, "_last_sync_completed_at", stale_at)
        resp = client.get("/health")
        assert resp.status_code == 503
        assert "stale" in resp.json()["detail"]


class TestApiData:
    def test_shape(self, client, toggl_client):
        archive = TogglArchive(main._DB_PATH)
        archive.upsert([{"id": 1, "project_id": 1, "start": "2026-04-01T10:00:00Z", "stop": "x", "duration": 3600}])

        resp = client.get("/api/data")
        assert resp.status_code == 200
        data = resp.json()

        assert data["projects"] == [{"id": 1, "name": "Project A", "color": "#4A90D9"}]
        assert data["synced_at"] is None
        assert data["targets"] == {}
        assert data["yearly_goals"] == {}
        for granularity in main.GRANULARITIES:
            assert granularity in data
            assert isinstance(data[granularity], list)

        daily_row = next(row for row in data["daily"] if row["period"] == "2026-04-01")
        assert daily_row["1"] == 1.0

    def test_no_project_time_and_archived_projects(self, client, toggl_client):
        archive = TogglArchive(main._DB_PATH)
        archive.upsert_catalogs({"projects": [{"id": 2, "name": "Old", "color": "", "active": False}]})
        archive.upsert([{"id": 1, "project_id": None, "start": "2026-04-01T10:00:00Z", "stop": "x", "duration": 1800}])
        archive.set_meta(LAST_SYNC_KEY, "2026-04-01T11:00:00+00:00")

        data = client.get("/api/data").json()

        assert [p["name"] for p in data["projects"]] == ["Project A", "No project"]
        assert data["daily"] == [{"period": "2026-04-01", "1": 0.0, str(NO_PROJECT_ID): 0.5}]
        assert data["synced_at"] == "2026-04-01T11:00:00+00:00"

    def test_cached_until_the_next_sync(self, client, toggl_client):
        archive = TogglArchive(main._DB_PATH)
        client.get("/api/data")
        archive.upsert([{"id": 1, "project_id": 1, "start": "2026-04-01T10:00:00Z", "stop": "x", "duration": 3600}])
        assert client.get("/api/data").json()["daily"] == []

        main._responses.clear()
        assert client.get("/api/data").json()["daily"] != []


class TestApiExport:
    @pytest.fixture
    def archive(self, client):
        archive = TogglArchive(main._DB_PATH)
        archive.upsert_catalogs(
            {
                "projects": [{"id": 1, "name": "Work", "color": "#1", "active": False}],
                "tags": [{"id": 5, "name": "focus"}],
                "clients": [{"id": 9, "name": "Acme"}],
            }
        )
        base = {"project_id": 1, "stop": "x", "duration": 3600, "description": "Report, draft"}
        archive.upsert(
            [
                {**base, "id": 1, "start": "2026-04-01T10:00:00+02:00", "tag_ids": [5], "billable": True},
                {**base, "id": 2, "start": "2026-04-02T10:00:00+02:00"},
            ]
        )
        archive.mark_deleted([2])
        return archive

    def test_json_has_everything(self, client, archive):
        data = client.get("/api/export").json()
        assert data["projects"] == [{"id": 1, "name": "Work", "color": "#1", "active": 0, "client_id": None}]
        assert (data["tags"], data["clients"]) == ([{"id": 5, "name": "focus"}], [{"id": 9, "name": "Acme"}])
        (entry,) = data["entries"]
        assert entry == {
            "id": 1,
            "start": "2026-04-01T10:00:00+02:00",
            "duration_secs": 3600,
            "description": "Report, draft",
            "project_id": 1,
            "task_id": None,
            "billable": True,
            "tag_ids": [5],
            "deleted_at": None,
        }

    def test_deleted_entries_on_request(self, client, archive):
        entries = client.get("/api/export", params={"include_deleted": True}).json()["entries"]
        assert [e["id"] for e in entries] == [1, 2]
        assert entries[1]["deleted_at"] is not None

    def test_csv(self, client, archive):
        resp = client.get("/api/export", params={"format": "csv"})
        assert resp.headers["content-type"].startswith("text/csv")
        assert "attachment" in resp.headers["content-disposition"]
        assert resp.text.splitlines() == [
            "id,start,duration_secs,description,project,tags,task_id,billable,deleted_at",
            '1,2026-04-01T10:00:00+02:00,3600,"Report, draft",Work,focus,,True,',
        ]


class TestApiTags:
    def test_hours_per_tag(self, client):
        archive = TogglArchive(main._DB_PATH)
        archive.upsert_catalogs(
            {"tags": [{"id": 5, "name": "Outdoors"}, {"id": 6, "name": "Admin"}, {"id": 7, "name": "Unused"}]}
        )
        base = {"project_id": 1, "stop": "x", "duration": 3600}
        archive.upsert(
            [
                {**base, "id": 1, "start": "2026-04-01T10:00:00Z", "tag_ids": [5, 6]},
                {**base, "id": 2, "start": "2026-04-02T10:00:00Z", "tag_ids": [8]},
                {**base, "id": 3, "start": "2026-04-02T12:00:00Z"},
            ]
        )

        data = client.get("/api/tags").json()

        assert data["tags"] == [
            {"id": 6, "name": "Admin"},
            {"id": 5, "name": "Outdoors"},
            {"id": 8, "name": "Tag 8"},
            {"id": 0, "name": "No tag"},
        ]
        assert data["daily"] == [
            {"period": "2026-04-01", "6": 1.0, "5": 1.0, "8": 0.0, "0": 0.0},
            {"period": "2026-04-02", "6": 0.0, "5": 0.0, "8": 1.0, "0": 1.0},
        ]
        assert data["yearly"] == [{"period": "2026", "6": 1.0, "5": 1.0, "8": 1.0, "0": 1.0}]

    def test_ignored_tags_are_left_out(self, client, monkeypatch):
        monkeypatch.setenv("TOGGL_IGNORED_TAGS", '["from: *"]')
        archive = TogglArchive(main._DB_PATH)
        archive.upsert_catalogs({"tags": [{"id": 5, "name": "gym"}, {"id": 6, "name": "from: Via Roma"}]})
        base = {"project_id": 1, "stop": "x", "duration": 3600, "start": "2026-04-01T10:00:00Z"}
        archive.upsert([{**base, "id": 1, "tag_ids": [5, 6]}, {**base, "id": 2, "tag_ids": [6]}])

        data = client.get("/api/tags").json()

        assert data["tags"] == [{"id": 5, "name": "gym"}, {"id": 0, "name": "No tag"}]
        assert data["daily"] == [{"period": "2026-04-01", "5": 1.0, "0": 1.0}]

    def test_empty_archive(self, client):
        assert client.get("/api/tags").json() == {"tags": [], **{g: [] for g in main.GRANULARITIES}}


class TestApiHeatmap:
    def test_shape(self, client):
        archive = TogglArchive(main._DB_PATH)
        archive.upsert([{"id": 1, "project_id": 1, "start": "2026-04-01T10:00:00Z", "stop": "x", "duration": 3600}])

        resp = client.get("/api/heatmap")
        assert resp.status_code == 200
        data = resp.json()
        assert data["days"] == [{"date": "2026-04-01", "total": 1.0, "by_project": {"1": 1.0}}]
        assert data["last_entry_iso"] == "2026-04-01T10:00:00Z"
        assert data["daily_target"] is None


class TestApiHours:
    def test_shape(self, client):
        archive = TogglArchive(main._DB_PATH)
        archive.upsert([{"id": 1, "project_id": 1, "start": "2026-04-01T10:00:00Z", "stop": "x", "duration": 3600}])

        resp = client.get("/api/hours")
        assert resp.status_code == 200
        assert resp.json()["slots"]


class TestApiSessions:
    def test_empty_archive(self, client):
        resp = client.get("/api/sessions")
        assert resp.status_code == 200
        assert resp.json() == {"descriptions": []}

    def test_build_sessions_data(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        yoga_days = ["2026-05-12", "2026-05-19", "2026-05-26", "2026-06-02", "2026-06-22", "2026-06-24"]
        rows = [
            {"id": i, "project_id": 1, "description": "Yoga", "start": f"{d}T18:00:00Z", "stop": "x", "duration": 3600}
            for i, d in enumerate(yoga_days, start=1)
        ]
        # older than 26 weeks: all-time only
        rows.append(
            {
                "id": 50,
                "project_id": 1,
                "description": "Yoga",
                "start": "2025-01-01T18:00:00Z",
                "stop": "x",
                "duration": 7200,
            }
        )
        # one-off: not recurring
        rows.append(
            {
                "id": 51,
                "project_id": 1,
                "description": "Documentary",
                "start": "2026-06-23T18:00:00Z",
                "stop": "x",
                "duration": 600,
            }
        )
        archive.upsert(rows)

        data = main._build_sessions_data(archive, date(2026, 6, 29))

        (yoga,) = data["descriptions"]
        assert yoga["description"] == "Yoga"
        assert yoga["last_4_weeks"]["count"] == 3
        assert yoga["last_12_weeks"]["count"] == 6
        assert yoga["all_time"]["count"] == 7
        assert yoga["weekly"][-1] == {"period": "2026-W26", "count": 2, "avg_secs": 3600}


class TestApiSessionsTypical:
    @staticmethod
    def _entry(entry_id: int, description: str, day: date, duration: int, hour: int = 13, minute: int = 0) -> dict:
        return {
            "id": entry_id,
            "project_id": 1,
            "description": description,
            "start": f"{day.isoformat()}T{hour:02d}:{minute:02d}:00+02:00",
            "stop": "x",
            "duration": duration,
        }

    def test_median_of_visits(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        today = date(2026, 10, 24)
        rows = [
            self._entry(1, "🧘 Yoga", date(2026, 10, 21), 9000),
            self._entry(2, "🧘 Yoga", date(2026, 10, 19), 8000),
            # restarted timer: same visit as entry 2
            self._entry(3, "🧘 Yoga", date(2026, 10, 19), 1000, hour=16),
            # short day: moves the mean, not the median
            self._entry(4, "🧘 Yoga", date(2026, 10, 2), 3000),
            # today, still in progress
            self._entry(5, "🧘 Yoga", today, 60),
            # before the 4-week window
            self._entry(6, "🧘 Yoga", date(2026, 9, 25), 100),
            self._entry(7, "Spanish", date(2026, 10, 21), 600),
        ]
        archive.upsert(rows)

        data = main._build_typical_session(archive, "YOGA", 4, today)

        assert data == {
            "description": "🧘 Yoga",
            "mode": "sum",
            "weeks": 4,
            "since": "2026-09-26",
            "until": "2026-10-23",
            "visits": 3,
            "minutes": 150,
            "median_secs": 9000,
            "avg_secs": 7000,
            "min_secs": 3000,
            "max_secs": 9000,
        }

    def test_span_measures_first_start_to_last_stop(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        today = date(2026, 10, 24)
        archive.upsert(
            [
                # arrival 13:00-13:20, then the workout under another title, then 15:00-15:30
                self._entry(1, "⏳ Gym preparation", date(2026, 10, 21), 1200, hour=13),
                self._entry(2, "⏳ Gym preparation", date(2026, 10, 21), 1800, hour=15),
                # one edge only: the span is that entry
                self._entry(3, "⏳ Gym preparation", date(2026, 10, 19), 600, hour=9),
                self._entry(4, "🏋️ Traditional Strength Training", date(2026, 10, 21), 4800, hour=13),
            ]
        )

        data = main._build_typical_session(archive, "gym preparation", 4, today, mode="span")

        assert data["mode"] == "span"
        assert data["visits"] == 2
        assert data["max_secs"] == 9000  # 13:00 to 15:30
        assert data["min_secs"] == 600
        assert main._build_typical_session(archive, "gym preparation", 4, today)["max_secs"] == 3000

    def test_span_mode_over_http(self, client):
        yesterday = date.today() - timedelta(days=1)
        TogglArchive(main._DB_PATH).upsert(
            [
                self._entry(1, "Gym preparation", yesterday, 600, hour=9),
                self._entry(2, "Gym preparation", yesterday, 600, hour=11),
            ]
        )
        resp = client.get("/api/sessions/typical", params={"description": "gym preparation", "mode": "span"})
        assert resp.status_code == 200
        assert resp.json()["minutes"] == 130
        assert client.get("/api/sessions/typical", params={"description": "gym", "mode": "both"}).status_code == 422

    def test_visit_runs_from_arriving_to_leaving(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        today = date(2026, 12, 24)
        day1, day2, day3, day4 = (date(2026, 12, d) for d in (16, 14, 7, 23))
        archive.upsert(
            [
                # a full visit: driving 12:36-12:45, preparation, workout, preparation 15:05-15:23, driving 15:23
                self._entry(1, "🚗 Driving", day1, 540, hour=12, minute=36),
                self._entry(2, "⏳ Gym preparation", day1, 420, hour=12, minute=45),
                self._entry(3, "🏋️ Traditional Strength Training", day1, 4740, hour=12, minute=57),
                self._entry(4, "⏳ Gym preparation", day1, 1080, hour=15, minute=5),
                self._entry(5, "🚗 Driving", day1, 600, hour=15, minute=23),
                # the first preparation wasn't tracked: the visit still starts when driving stops (13:05)
                self._entry(6, "🚗 Driving", day2, 360, hour=12, minute=59),
                self._entry(7, "⏳ Gym preparation", day2, 1260, hour=15, minute=14),
                self._entry(8, "🚗 Driving", day2, 720, hour=15, minute=36),
                # no drive soon after: the next one, hours later, is another trip, so the day is left out
                self._entry(9, "🚗 Driving", day3, 480, hour=16, minute=39),
                self._entry(10, "⏳ Gym preparation", day3, 1560, hour=18, minute=46),
                self._entry(11, "🚗 Driving", day3, 600, hour=23, minute=29),
                # the earlier drive of the day doesn't count: arriving is the last drive before
                self._entry(12, "🚗 Driving", day4, 480, hour=13, minute=21),
                self._entry(13, "🚗 Driving", day4, 360, hour=14, minute=48),
                self._entry(14, "⏳ Gym preparation", day4, 960, hour=17, minute=20),
                self._entry(15, "🚗 Driving", day4, 1080, hour=17, minute=37),
            ]
        )

        data = main._build_typical_session(archive, "gym preparation", 4, today, mode="visit", edge="driving")

        assert data["mode"] == "visit"
        assert data["edges"] == ["🚗 Driving"]
        assert data["visits"] == 3
        assert data["max_secs"] == 163 * 60  # 14:54 to 17:37
        assert data["min_secs"] == 151 * 60  # 13:05 to 15:36
        assert data["median_secs"] == 158 * 60  # 12:45 to 15:23
        # the last preparation of each counted visit: 18, 21 and 16 minutes
        assert data["final_minutes"] == 18
        assert (data["final_min_secs"], data["final_max_secs"]) == (960, 1260)

    def test_visit_errors(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        today = date(2026, 12, 24)
        archive.upsert([self._entry(1, "⏳ Gym preparation", date(2026, 12, 21), 600)])
        for edge, status in ((None, 422), ("driving", 404)):
            with pytest.raises(main.HTTPException) as exc:
                main._build_typical_session(archive, "gym preparation", 4, today, mode="visit", edge=edge)
            assert exc.value.status_code == status
        archive.upsert([self._entry(2, "🚗 Driving", date(2026, 12, 20), 600)])
        with pytest.raises(main.HTTPException) as exc:  # a drive, but not on a gym day
            main._build_typical_session(archive, "gym preparation", 4, today, mode="visit", edge="driving")
        assert exc.value.status_code == 404

    def test_visit_mode_over_http(self, client):
        yesterday = date.today() - timedelta(days=1)
        TogglArchive(main._DB_PATH).upsert(
            [
                self._entry(1, "Driving", yesterday, 600, hour=9),
                self._entry(2, "Gym preparation", yesterday, 600, hour=10),
                self._entry(3, "Driving", yesterday, 600, hour=10, minute=20),
            ]
        )
        params = {"description": "gym preparation", "mode": "visit", "edge": "driving"}
        resp = client.get("/api/sessions/typical", params=params)
        assert resp.status_code == 200
        assert resp.json()["minutes"] == 70  # 09:10 to 10:20
        assert client.get("/api/sessions/typical", params={**params, "edge": ""}).status_code == 422

    def test_window_start_is_inclusive(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert([self._entry(1, "Yoga", date(2026, 10, 17), 3600)])
        assert main._build_typical_session(archive, "yoga", 1, date(2026, 10, 24))["visits"] == 1
        with pytest.raises(main.HTTPException) as exc:
            main._build_typical_session(archive, "yoga", 1, date(2026, 10, 25))
        assert exc.value.status_code == 404

    def test_404_when_nothing_matches(self, client):
        resp = client.get("/api/sessions/typical", params={"description": "yoga"})
        assert resp.status_code == 404

    def test_409_when_ambiguous(self, client):
        yesterday = date.today() - timedelta(days=1)
        TogglArchive(main._DB_PATH).upsert(
            [self._entry(1, "Yoga flow", yesterday, 3600), self._entry(2, "Yoga stretch", yesterday, 3600)]
        )
        resp = client.get("/api/sessions/typical", params={"description": "yoga"})
        assert resp.status_code == 409
        assert resp.json()["detail"]["matches"] == ["Yoga flow", "Yoga stretch"]

    def test_full_title_without_emoji_or_punctuation(self, client):
        yesterday = date.today() - timedelta(days=1)
        TogglArchive(main._DB_PATH).upsert([self._entry(1, "🧘 Yoga + stretch", yesterday, 3600)])
        # "+" in a query string decodes to a space, as an iOS Shortcut would send it
        resp = client.get("/api/sessions/typical?description=yoga+stretch")
        assert resp.status_code == 200
        assert resp.json()["description"] == "🧘 Yoga + stretch"
        encoded = client.get("/api/sessions/typical", params={"description": "🧘 Yoga + stretch"})
        assert encoded.json()["description"] == "🧘 Yoga + stretch"

    def test_endpoint(self, client):
        yesterday = date.today() - timedelta(days=1)
        TogglArchive(main._DB_PATH).upsert([self._entry(1, "Yoga", yesterday, 5400)])
        resp = client.get("/api/sessions/typical", params={"description": "yoga", "weeks": 2})
        assert resp.status_code == 200
        assert resp.json()["minutes"] == 90

    def test_rejects_bad_weeks(self, client):
        assert client.get("/api/sessions/typical", params={"description": "yoga", "weeks": 0}).status_code == 422
        assert client.get("/api/sessions/typical", params={"description": "yoga", "weeks": 53}).status_code == 422


class TestDashboard:
    def test_serves_html(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/html")
        assert "Toggl Insights" in resp.text

    def test_serves_chartjs(self, client, tmp_path, monkeypatch):
        chartjs = tmp_path / "chart.umd.min.js"
        chartjs.write_text("/*! Chart.js */")
        monkeypatch.setattr(main, "_CHARTJS", str(chartjs))
        resp = client.get("/static/chart.umd.min.js")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/javascript")
        assert resp.text == "/*! Chart.js */"

    def test_chartjs_missing_is_404(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(main, "_CHARTJS", str(tmp_path / "absent.js"))
        assert client.get("/static/chart.umd.min.js").status_code == 404


class TestServe:
    @pytest.mark.parametrize(("env", "port"), [({}, 8080), ({"PORT": "9090"}, 9090)])
    def test_listens_on_port(self, monkeypatch, env, port):
        monkeypatch.delenv("PORT", raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        with patch("uvicorn.run") as run:
            main.serve()
        assert run.call_args.kwargs["port"] == port

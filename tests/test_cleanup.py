"""Unit tests for toggl_insights.cleanup: the spurious-entry rules, apply/restore and the write client."""

import json
from datetime import date
from typing import cast
from unittest.mock import Mock, patch

import pytest
import requests

import toggl_insights.cleanup as cleanup
from toggl_insights.cleanup import (
    DAILY,
    LONG,
    STUB,
    BackupLog,
    CleanupThresholds,
    Scan,
    covered_secs,
    find_spurious,
    is_once_a_day,
)
from toggl_insights.toggl import (
    LEAKY_BUCKET_RETRY_SECONDS,
    RATE_LIMIT_RETRY_DELAY_SECONDS,
    TogglArchive,
    TogglQuotaExhausted,
    TogglWriteClient,
)

THRESHOLDS = CleanupThresholds()


def _e(entry_id: int, start: str, duration: int, description: str = "Yoga") -> dict:
    return {"id": entry_id, "description": description, "start": start, "duration": duration}


class TestCoveredSecs:
    def test_leaves_gaps_out(self):
        assert covered_secs([_e(1, "2026-06-01T10:00:00+02:00", 600), _e(2, "2026-06-01T10:20:00+02:00", 600)]) == 1200

    def test_counts_overlaps_once(self):
        assert covered_secs([_e(1, "2026-06-01T10:00:00+02:00", 600), _e(2, "2026-06-01T10:05:00+02:00", 600)]) == 900

    def test_duplicate_counts_once(self):
        assert covered_secs([_e(1, "2026-06-01T10:00:00+02:00", 600), _e(2, "2026-06-01T10:00:00+02:00", 600)]) == 600


class TestFindSpurious:
    def _find(self, entries: list[dict], median: int = 3600, daily: bool = False) -> list:
        scan = Scan({"Yoga": entries}, {"Yoga": median}, frozenset({"Yoga"} if daily else ()))
        return find_spurious(scan, THRESHOLDS)

    def test_stub_below_a_tenth_of_the_median(self):
        (c,) = self._find([_e(1, "2026-06-01T10:00:00+02:00", 300)])
        assert (c.rule, [e["id"] for e in c.entries]) == (STUB, [1])

    def test_stub_below_the_absolute_minimum_for_short_activities(self):
        (c,) = self._find([_e(1, "2026-06-01T10:00:00+02:00", 45)], median=300)
        assert c.rule == STUB

    def test_usual_entries_are_left_alone(self):
        assert self._find([_e(1, "2026-06-01T10:00:00+02:00", 3000), _e(2, "2026-06-02T10:00:00+02:00", 4000)]) == []

    def test_forgotten_timer_is_reported(self):
        (c,) = self._find([_e(1, "2026-06-01T10:00:00+02:00", 4 * 3600)])
        assert c.rule == LONG

    def test_long_needs_the_absolute_minimum_too(self):
        # 3x a 10-minute median, but well under 2 hours: a long drive, not a forgotten timer
        assert self._find([_e(1, "2026-06-01T10:00:00+02:00", 40 * 60)], median=600) == []

    def test_activities_that_repeat_in_a_day_are_never_merged(self):
        entries = [
            _e(1, "2026-06-01T10:00:00+02:00", 600),
            _e(2, "2026-06-01T10:11:00+02:00", 600),  # 1 minute later
            _e(3, "2026-06-01T10:15:00+02:00", 600),  # overlapping
        ]
        assert self._find(entries, median=600) == []

    def test_once_a_day_activity_is_merged_by_covered_time(self):
        entries = [_e(1, "2026-06-01T10:00:00+02:00", 1800), _e(2, "2026-06-01T10:48:00+02:00", 1500)]
        (c,) = self._find(entries, daily=True)
        assert c.rule == DAILY
        assert [e["id"] for e in c.entries] == [1, 2]
        assert c.merged_secs == 3300

    def test_once_a_day_merge_keeps_short_pieces(self):
        entries = [
            _e(1, "2026-06-01T10:00:00+02:00", 1800),
            _e(2, "2026-06-01T10:31:00+02:00", 10),
            _e(3, "2026-06-01T10:32:00+02:00", 1500),
        ]
        (c,) = self._find(entries, daily=True)
        assert (c.rule, [e["id"] for e in c.entries], c.merged_secs) == (DAILY, [1, 2, 3], 3310)

    def test_once_a_day_duplicate_merges_away(self):
        entries = [_e(1, "2026-06-01T10:00:00+02:00", 1800), _e(2, "2026-06-01T10:00:00+02:00", 1800)]
        (c,) = self._find(entries, daily=True)
        assert (c.rule, c.merged_secs) == (DAILY, 1800)

    def test_once_a_day_lone_stub_is_deleted(self):
        (c,) = self._find([_e(1, "2026-06-01T10:00:00+02:00", 20)], daily=True)
        assert c.rule == STUB

    def test_once_a_day_entries_on_different_days_stay(self):
        entries = [_e(1, "2026-06-01T23:00:00+02:00", 3540), _e(2, "2026-06-02T00:00:00+02:00", 1800)]
        assert self._find(entries, daily=True) == []

    def test_forgotten_timer_is_never_merged(self):
        entries = [_e(1, "2026-06-01T10:00:00+02:00", 1800), _e(2, "2026-06-01T10:31:00+02:00", 5 * 3600)]
        assert [c.rule for c in self._find(entries, daily=True)] == [LONG]

    def test_description_without_median_is_skipped(self):
        assert find_spurious(Scan({"Yoga": [_e(1, "2026-06-01T10:00:00+02:00", 5)]}, {}), THRESHOLDS) == []


class TestIsOnceADay:
    @staticmethod
    def _days(singles: int, doubles: int) -> list[dict]:
        entries, n = [], 0
        for day in range(1, singles + doubles + 1):
            for hour in (10, 18)[: 1 if day <= singles else 2]:
                n += 1
                entries.append(_e(n, f"2026-06-{day:02d}T{hour}:00:00+02:00", 3600))
        return entries

    def test_nearly_always_one_entry(self):
        assert is_once_a_day(self._days(singles=19, doubles=1), 3600, THRESHOLDS)

    def test_often_several_entries(self):
        assert not is_once_a_day(self._days(singles=5, doubles=5), 3600, THRESHOLDS)

    def test_needs_enough_days(self):
        assert not is_once_a_day(self._days(singles=7, doubles=0), 3600, THRESHOLDS)

    def test_stubs_do_not_count_as_a_second_entry(self):
        entries = [*self._days(singles=10, doubles=0), _e(99, "2026-06-01T12:00:00+02:00", 20)]
        assert is_once_a_day(entries, 3600, THRESHOLDS)


class TestThresholdsFromEnv:
    def test_overrides_and_bad_values(self, monkeypatch):
        monkeypatch.setenv("CLEANUP_DAILY_MIN_DAYS", "5")
        monkeypatch.setenv("CLEANUP_STUB_RATIO", "not-a-number")
        t = CleanupThresholds.from_env()
        assert t.daily_min_days == 5
        assert t.stub_ratio == CleanupThresholds().stub_ratio


def _row(entry_id: int, day: str, duration: int, description: str = "Yoga", hour: int = 10) -> dict:
    return {
        "id": entry_id,
        "project_id": 7,
        "description": description,
        "start": f"{day}T{hour:02d}:00:00+02:00",
        "stop": "x",
        "duration": duration,
    }


def _weekly_yoga(start_id: int = 100) -> list[dict]:
    """A recurring 1-hour Yoga session every week since April, so the median is 3600."""
    days = [date.fromordinal(date(2026, 4, 6).toordinal() + 7 * i).isoformat() for i in range(12)]
    return [_row(start_id + i, d, 3600) for i, d in enumerate(days)]


class TestCollect:
    def test_recurring_entries_and_medians_without_today(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        today = date(2026, 6, 29)
        archive.upsert([*_weekly_yoga(), _row(1, "2026-06-28", 20), _row(2, "2026-06-29", 20)])

        scan = cleanup.collect(archive, today, date(2026, 6, 1), None, THRESHOLDS)

        assert scan.medians == {"Yoga": 3600}
        assert [e["id"] for e in scan.entries["Yoga"] if e["start"] >= "2026-06-28"] == [1]
        assert scan.daily == {"Yoga"}

    def test_activity_repeating_in_a_day_is_not_once_a_day(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        twice = [_row(200 + r["id"], r["start"][:10], 3600, hour=18) for r in _weekly_yoga()]
        archive.upsert([*_weekly_yoga(), *twice])
        scan = cleanup.collect(archive, date(2026, 6, 29), date(2026, 6, 1), None, THRESHOLDS)
        assert scan.daily == frozenset()

    def test_description_filter(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert(_weekly_yoga())
        scan = cleanup.collect(archive, date(2026, 6, 29), date(2026, 6, 1), "spanish", THRESHOLDS)
        assert scan.entries == {}


class FakeWriter:
    """Records calls; get_entry answers from `remote` like Toggl would (None once deleted)."""

    def __init__(self, remote: dict[int, dict], log: BackupLog) -> None:
        self.remote = remote
        self.log = log
        self.calls: list[tuple] = []
        self.next_id = 9000
        self.quota_remaining: int | None = None
        self.fail_on_delete: Exception | None = None

    def get_entry(self, entry_id):
        return self.remote.get(entry_id)

    def delete_entry(self, entry_id):
        # the backup must already hold this entry when Toggl deletes it
        assert any(r["entry"]["id"] == entry_id for r in self._logged())
        if self.fail_on_delete:
            raise self.fail_on_delete
        self.calls.append(("delete", entry_id))
        del self.remote[entry_id]

    def update_duration(self, entry_id, start, duration):
        assert any(r["entry"]["id"] == entry_id for r in self._logged())
        self.calls.append(("update", entry_id, duration))

    def create_entry(self, original):
        self.next_id += 1
        self.calls.append(("create", original.get("id")))
        return {**original, "id": self.next_id}

    def _logged(self) -> list[dict]:
        with open(self.log.path) as f:
            return [json.loads(line) for line in f]


def _remote(row: dict) -> dict:
    """The same entry as Toggl's GET /me/time_entries/{id} returns it (UTC start)."""
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "description": row["description"],
        "start": "x",
        "duration": row["duration"],
        "tag_ids": [3],
    }


class TestApplyAndRestore:
    def _setup(self, tmp_path, rows):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert(rows)
        log = BackupLog(str(tmp_path / "backup.jsonl"))
        writer = FakeWriter({r["id"]: _remote(r) for r in rows}, log)
        return archive, log, writer

    def _ids(self, archive) -> list[int]:
        return sorted(e["id"] for e in archive.get_described_entries(since="2000-01-01"))

    def test_stub_and_daily_merge_then_restore(self, tmp_path):
        rows = [_row(1, "2026-06-01", 1800), _row(2, "2026-06-01", 1500, hour=11), _row(3, "2026-06-02", 10)]
        archive, log, writer = self._setup(tmp_path, rows)
        candidates = [
            cleanup.Candidate(STUB, "Yoga", 3600, (rows[2],)),
            cleanup.Candidate(DAILY, "Yoga", 3600, (rows[0], rows[1]), 3300),
            cleanup.Candidate(LONG, "Yoga", 3600, (rows[0],)),
        ]

        assert len(list(cleanup.apply(candidates, writer, archive, log, "run1"))) == 2

        assert writer.calls == [("delete", 3), ("update", 1, 3300), ("delete", 2)]
        assert self._ids(archive) == [1]
        assert archive.get_entries(7) == [{"start": "2026-06-01T10:00:00+02:00", "duration": 3300}]

        writer.calls.clear()
        assert cleanup.restore("run1", writer, archive, log) == 3

        assert writer.calls == [("create", 2), ("update", 1, 1800), ("create", 3)]
        restored = {(e["start"], e["duration"]) for e in archive.get_described_entries(since="2000-01-01")}
        assert restored == {(r["start"], r["duration"]) for r in rows}
        recreated = [row for entry_id, row in archive.rows_by_id().items() if entry_id > 9000]
        assert {row[-1] for row in recreated} == {"[3]"}  # tags came back with the entries
        with pytest.raises(SystemExit, match="already restored"):
            cleanup.restore("run1", writer, archive, log)

    def test_entry_already_gone_from_toggl(self, tmp_path):
        rows = [_row(1, "2026-06-02", 10)]
        archive, log, writer = self._setup(tmp_path, rows)
        writer.remote.clear()

        list(cleanup.apply([cleanup.Candidate(STUB, "Yoga", 3600, (rows[0],))], writer, archive, log, "run1"))

        assert writer.calls == []
        assert self._ids(archive) == []

    def test_restore_skips_a_delete_that_never_happened(self, tmp_path):
        rows = [_row(1, "2026-06-02", 10)]
        archive, log, writer = self._setup(tmp_path, rows)
        writer.fail_on_delete = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            list(cleanup.apply([cleanup.Candidate(STUB, "Yoga", 3600, (rows[0],))], writer, archive, log, "run1"))

        assert cleanup.restore("run1", writer, archive, log) == 1
        assert writer.calls == []  # still in Toggl: not re-created

    def test_restore_unknown_run(self, tmp_path):
        archive, log, writer = self._setup(tmp_path, [])
        with pytest.raises(SystemExit, match="No changes"):
            cleanup.restore("nope", writer, archive, log)


class TestDeletedEntries:
    def _archive(self, tmp_path):
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        rows = [{**_row(1, "2026-06-01", 1800), "tag_ids": [3]}, _row(2, "2026-06-02", 600)]
        archive.upsert(rows)
        archive.mark_deleted([1])
        return archive

    def test_list(self, tmp_path):
        out = cleanup.list_deleted(self._archive(tmp_path))
        assert out.splitlines()[0].startswith("1 archived entries deleted in Toggl")
        assert out.splitlines()[1].startswith("  #1  2026-06-01T10:00  30m  Yoga  (deleted ")
        assert cleanup.list_deleted(TogglArchive(str(tmp_path / "empty.db"))) == "No archived entry is marked deleted."

    def test_undelete_recreates_from_the_archive(self, tmp_path):
        archive = self._archive(tmp_path)
        writer = FakeWriter({}, BackupLog(str(tmp_path / "backup.jsonl")))
        assert cleanup.undelete([1], writer, archive) == 1
        assert writer.calls == [("create", None)]
        recreated = [e for e in archive.entries() if e["id"] > 9000]
        assert [(e["start_iso"], e["duration_secs"], e["tag_ids"]) for e in recreated] == [
            ("2026-06-01T10:00:00+02:00", 1800, [3])
        ]

    def test_undelete_skips_what_toggl_still_has_and_rejects_live_ids(self, tmp_path):
        archive = self._archive(tmp_path)
        writer = FakeWriter({1: {"id": 1}}, BackupLog(str(tmp_path / "backup.jsonl")))
        assert cleanup.undelete([1], writer, archive) == 0
        with pytest.raises(SystemExit, match="#2"):
            cleanup.undelete([2], writer, archive)


class TestWithinBudget:
    @staticmethod
    def _c(rule: str, n: int) -> cleanup.Candidate:
        return cleanup.Candidate(rule, "Yoga", 3600, tuple(_e(i, "2026-06-01T10:00:00+02:00", 60) for i in range(n)))

    def test_counts_writes_and_never_splits_a_merge(self):
        stubs = [self._c(STUB, 1) for _ in range(3)]
        merge = self._c(DAILY, 3)
        now, later = cleanup.within_budget([*stubs, merge, self._c(LONG, 1)], max_writes=4)
        assert now == stubs
        assert later == [merge]

    def test_keeps_order_once_one_is_left_out(self):
        merge, stub = self._c(DAILY, 3), self._c(STUB, 1)
        now, later = cleanup.within_budget([self._c(STUB, 1), merge, stub], max_writes=3)
        assert len(now) == 1
        assert later == [merge, stub]

    def test_one_candidate_over_the_whole_budget_still_goes(self):
        merge = self._c(DAILY, 6)
        assert cleanup.within_budget([merge], max_writes=4) == ([merge], [])


class TestTruncate:
    def test_cuts_with_a_count(self, monkeypatch):
        monkeypatch.setattr(cleanup, "_MESSAGE_MAX_CHARS", 25)
        assert cleanup._truncate(["a" * 10, "b" * 10, "c" * 10, "d"]) == ["a" * 10, "b" * 10, "…and 2 more"]


class TestRunScheduled:
    TODAY = date(2026, 6, 29)

    def _run(
        self,
        tmp_path,
        monkeypatch,
        extra: list[dict],
        max_writes: int = 12,
        quota: int | None = None,
        fail_on_delete: Exception | None = None,
        history_checks: tuple[dict, ...] = ({"complete": True},),
    ):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        monkeypatch.setenv("APPRISE_URL", "http://apprise/notify/x")
        monkeypatch.setenv("CLEANUP_MAX_WRITES", str(max_writes))
        self.sent: list[tuple[str, list[str]]] = []

        def send(url: str, title: str, lines: list[str]) -> bool:
            self.sent.append((title, lines))
            return True

        monkeypatch.setattr(cleanup, "_send_alert", send)
        rows = [*_weekly_yoga(), *extra]
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        archive.upsert(rows)
        for i, check in enumerate(history_checks):
            with patch("toggl_insights.toggl.datetime", wraps=cleanup.datetime) as fake_dt:
                fake_dt.now.return_value = cleanup.datetime.now(tz=cleanup.UTC) - cleanup.timedelta(hours=i + 1)
                archive.record_history_check(**check)
        log = BackupLog(str(tmp_path / "backup.jsonl"))
        writer = FakeWriter({r["id"]: _remote(r) for r in rows}, log)
        writer.quota_remaining = quota
        writer.fail_on_delete = fail_on_delete
        self.writer = writer
        cleanup.run_scheduled(archive, cast(TogglWriteClient, writer), log, self.TODAY)
        return self.sent

    def test_applies_within_the_budget_and_reports(self, tmp_path, monkeypatch):
        stubs = [_row(1, "2026-06-23", 20), _row(2, "2026-06-24", 20), _row(3, "2026-06-25", 20)]
        ((title, lines),) = self._run(tmp_path, monkeypatch, stubs, max_writes=2)
        assert title == "Toggl cleanup"
        assert lines[0].startswith("Fixed 2 · undo: toggl-cleanup --restore ")
        assert lines[1:3] == ["• 23 Jun Yoga: deleted a 20s entry", "• 24 Jun Yoga: deleted a 20s entry"]
        assert lines[-2:] == ["1 left for next week (Toggl quota)", "History vs Toggl: matches"]
        assert self.writer.calls == [("delete", 1), ("delete", 2)]

    def test_daily_merge_is_reported(self, tmp_path, monkeypatch):
        split = [_row(1, "2026-06-24", 1800), _row(2, "2026-06-24", 1500, hour=11)]
        ((_, lines),) = self._run(tmp_path, monkeypatch, split)
        assert lines[1] == "• 24 Jun Yoga: merged 2 entries → 55m"

    def test_silent_when_nothing_to_report(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, []) == []

    def test_lists_only_last_weeks_forgotten_timers(self, tmp_path, monkeypatch):
        longs = [_row(1, "2026-06-26", 4 * 3600), _row(2, "2026-06-10", 4 * 3600)]
        ((_, lines),) = self._run(tmp_path, monkeypatch, longs)
        assert lines == [
            "To review (last 7 days):",
            "• 26 Jun Yoga: 4h 00m, forgotten timer?",
            "History vs Toggl: matches",
        ]
        assert self.writer.calls == []

    def test_stops_before_a_change_the_quota_cannot_cover(self, tmp_path, monkeypatch):
        ((_, lines),) = self._run(tmp_path, monkeypatch, [_row(1, "2026-06-23", 20)], quota=2)
        assert lines == [
            "Stopped early: only 2 Toggl requests left this hour",
            "1 left for next week (Toggl quota)",
            "History vs Toggl: matches",
        ]
        assert self.writer.calls == []

    def test_history_corrections_alone_are_worth_a_message(self, tmp_path, monkeypatch):
        checks = ({"complete": True, "added": 3, "removed": 1}, {"complete": True, "updated": 2}, {"complete": False})
        ((_, lines),) = self._run(tmp_path, monkeypatch, [], history_checks=checks)
        assert lines == ["History vs Toggl: 3 added, 2 updated, 1 deleted this week"]

    def test_no_complete_history_check_is_reported(self, tmp_path, monkeypatch):
        ((_, lines),) = self._run(tmp_path, monkeypatch, [], history_checks=({"complete": False},))
        assert lines == ["History vs Toggl: no complete check in the last 7 days"]

    def test_held_removals_are_reported_from_the_latest_check(self, tmp_path, monkeypatch):
        checks = ({"complete": True, "refused": 40}, {"complete": True, "refused": 40, "removed": 40})
        ((_, lines),) = self._run(tmp_path, monkeypatch, [], history_checks=checks)
        assert lines == [
            "History vs Toggl: 0 added, 0 updated, 40 deleted this week; 40 more gone from Toggl, "
            "too many at once: marked deleted once missing for a day"
        ]

    def test_unexpected_error_is_reported_with_the_undo(self, tmp_path, monkeypatch):
        stubs = [_row(1, "2026-06-23", 20), _row(2, "2026-06-24", 20)]
        with pytest.raises(SystemExit) as exc:
            self._run(tmp_path, monkeypatch, stubs, fail_on_delete=RuntimeError("boom"))
        assert exc.value.code == 1
        ((title, lines),) = self.sent
        assert title == "Toggl cleanup"
        assert lines[0].startswith("Stopped: boom. Undo what it changed with --restore ")


class TestMain:
    def test_report_only_never_writes(self, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("TOGGL_IGNORED_DESCRIPTIONS", raising=False)
        db_path = str(tmp_path / "toggl.db")
        monkeypatch.setenv("TOGGL_DB_PATH", db_path)
        TogglArchive(db_path).upsert([*_weekly_yoga(), _row(1, "2026-06-28", 20)])
        monkeypatch.setattr(cleanup, "local_today", lambda: date(2026, 6, 29))
        with patch.object(cleanup, "TogglWriteClient", side_effect=AssertionError("no writes in report mode")):
            cleanup.main(["--since", "2026-06-01"])
        out = capsys.readouterr().out
        assert "Stubs, to delete (1)" in out
        assert "Report only" in out


def _response(status: int, body: dict | None = None, headers: dict | None = None) -> Mock:
    response = Mock(status_code=status, headers=headers or {}, content=json.dumps(body).encode() if body else b"")
    response.json.return_value = body
    if status >= 400:
        response.raise_for_status.side_effect = requests.exceptions.HTTPError(response=response)
    return response


class TestTogglWriteClient:
    def test_update_keeps_start_and_sets_matching_stop(self):
        client = TogglWriteClient("token", 123)
        with patch("requests.request", return_value=_response(200, {"id": 1})) as req:
            client.update_duration(1, "2026-06-01T08:00:00+00:00", 3300)
        method, url = req.call_args.args
        assert (method, url) == ("PUT", "https://api.track.toggl.com/api/v9/workspaces/123/time_entries/1")
        assert req.call_args.kwargs["json"] == {
            "start": "2026-06-01T08:00:00Z",
            "stop": "2026-06-01T08:55:00Z",
            "duration": 3300,
        }

    def test_create_copies_the_original(self):
        client = TogglWriteClient("token", 123)
        original = {
            "id": 1,
            "project_id": 7,
            "task_id": None,
            "description": "Yoga",
            "start": "2026-06-01T10:00:00+02:00",
            "duration": 600,
            "billable": False,
            "tag_ids": [3],
        }
        with patch("requests.request", return_value=_response(200, {"id": 2})) as req:
            assert client.create_entry(original)["id"] == 2
        assert req.call_args.kwargs["json"] == {
            "created_with": "toggl-insights",
            "workspace_id": 123,
            "start": "2026-06-01T08:00:00Z",
            "duration": 600,
            "project_id": 7,
            "description": "Yoga",
            "billable": False,
            "tag_ids": [3],
        }

    def test_get_missing_entry_is_none(self):
        with patch("requests.request", return_value=_response(404)):
            assert TogglWriteClient("token", 123).get_entry(1) is None

    def test_delete_with_empty_body(self):
        with patch("requests.request", return_value=_response(200)) as req:
            TogglWriteClient("token", 123).delete_entry(1)
        assert req.call_args.args[0] == "DELETE"

    def test_waits_out_the_quota_then_retries(self):
        with patch("requests.request", side_effect=[_response(402), _response(200, {"id": 1})]):
            with patch("time.sleep") as sleep:
                assert TogglWriteClient("token", 123).get_entry(1) == {"id": 1}
        sleep.assert_called_once_with(RATE_LIMIT_RETRY_DELAY_SECONDS)

    def test_quota_raises_instead_of_waiting_when_told_to(self):
        client = TogglWriteClient("token", 123, wait_on_quota=False)
        with patch("requests.request", return_value=_response(402, headers={"x-toggl-quota-resets-in": "900"})):
            with patch("time.sleep") as sleep:
                with pytest.raises(TogglQuotaExhausted, match="900"):
                    client.delete_entry(1)
        sleep.assert_not_called()

    def test_leaky_bucket_429_is_retried(self):
        with patch("requests.request", side_effect=[_response(429), _response(200, {"id": 1})]):
            with patch("time.sleep") as sleep:
                assert TogglWriteClient("token", 123).get_entry(1) == {"id": 1}
        sleep.assert_called_once_with(LEAKY_BUCKET_RETRY_SECONDS)

    def test_tracks_the_workspace_quota_only(self):
        client = TogglWriteClient("token", 123)
        with (
            patch("requests.request", return_value=_response(200, {"id": 1}, {"x-toggl-quota-remaining": "7"})),
            patch("time.sleep"),
        ):
            client.get_entry(1)  # /me/... has a quota of its own
            assert client.quota_remaining is None
            client.delete_entry(1)
        assert client.quota_remaining == 7

    def test_paces_back_to_back_requests(self):
        client = TogglWriteClient("token", 123)
        with patch("requests.request", return_value=_response(200)):
            with patch("time.sleep") as sleep:
                client.delete_entry(1)
                client.delete_entry(2)
        (pause,) = sleep.call_args.args
        assert 0 < pause <= 1

    def test_other_errors_raise(self):
        with patch("requests.request", return_value=_response(500)):
            with pytest.raises(requests.exceptions.HTTPError):
                TogglWriteClient("token", 123).delete_entry(1)

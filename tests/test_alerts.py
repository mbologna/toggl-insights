"""Unit tests for alerts.py pure-function helpers."""

import http.server
import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from toggl_insights import alerts
from toggl_insights.alerts import (
    _alert_if_stale,
    _apprise_api_url,
    _archive,
    _change,
    _hours_for_month,
    _hours_for_week,
    _last_completed_iso_week,
    _rate,
    _rolling_monthly_avg,
    _rolling_weekly_avg,
    _send_alert,
    _shift_month,
    _week_label,
    _year_ago_monday,
    run_monthly_report,
    run_session_gap_alerts,
    run_weekly_digest,
    run_year_ago,
)
from toggl_insights.toggl import LAST_SYNC_KEY, TogglArchive

# A recent LAST_SYNC_KEY, so the stale-archive meta-alert stays quiet.
_JUST_SYNCED = datetime.now(tz=UTC).isoformat()


def _entry(start: str, duration_s: int) -> dict:
    return {"start": start, "duration": duration_s}


def _recorder(sent: list[tuple[str, list[str]]]):
    """A _send_alert stand-in that records (title, lines) and reports success."""

    def fake_send(url: str, title: str, lines: list[str]) -> bool:
        sent.append((title, lines))
        return True

    return fake_send


# ---------------------------------------------------------------------------
# _send_alert
# ---------------------------------------------------------------------------


class _StubApprise:
    """A local Apprise API stand-in answering every POST with one status (after
    `delay` seconds); records the requests."""

    def __init__(self, status, delay=0.0):
        calls = self.calls = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length", 0))
                calls.append((self.path, self.headers.get("content-type"), json.loads(self.rfile.read(length))))
                time.sleep(delay)
                self.send_response(status)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/notify/toggl"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def apprise_stub(monkeypatch):
    """Starts _StubApprise servers; no wait before a retry, and no dry run."""
    monkeypatch.setattr(alerts, "_APPRISE_RETRY_WAIT_SECONDS", 0)
    monkeypatch.delenv("ALERT_DRY_RUN", raising=False)
    servers = []

    def start(status, delay=0.0):
        servers.append(_StubApprise(status, delay))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


class TestSendAlert:
    def test_dry_run_short_circuits(self, monkeypatch, apprise_stub):
        ok = apprise_stub(200)
        monkeypatch.setenv("ALERT_DRY_RUN", "true")
        assert _send_alert(ok.url, "t", ["a", "b"]) is True
        assert ok.calls == []

    def test_sends_an_info_notification_as_json_to_the_key(self, apprise_stub):
        ok = apprise_stub(200)
        assert _send_alert(ok.url, "t", ["line", "two"]) is True
        assert ok.calls == [("/notify/toggl", "application/json", {"title": "t", "body": "line\ntwo", "type": "info"})]

    def test_timeout_is_generous_and_covers_the_connect(self):
        # Must tolerate a cold VPN connect to a fallback server (was 3.05s).
        assert alerts._APPRISE_TIMEOUT >= 10
        assert _apprise_api_url("http://apprise:8000/notify/toggl", 15.0) == (
            "apprise://apprise:8000/toggl?method=json&version=1&retry=1&wait=1&cto=15&rto=15"
        )
        assert _apprise_api_url("https://example.org/apprise/notify/k?x=y", 2.5) == (
            "apprises://example.org/apprise/k?method=json&version=1&retry=1&wait=1&cto=2.5&rto=2.5"
        )

    def test_a_reply_slower_than_the_timeout_is_not_delivered(self, monkeypatch, apprise_stub):
        monkeypatch.setattr(alerts, "_APPRISE_TIMEOUT", 0.2)
        slow = apprise_stub(200, delay=1.0)
        assert _send_alert(slow.url, "t", ["line"]) is False

    def test_server_error_is_retried_once_then_returns_false(self, apprise_stub):
        down = apprise_stub(500)
        assert _send_alert(down.url, "t", ["line"]) is False
        assert len(down.calls) == 2

    def test_no_configuration_204_counts_as_not_delivered(self, apprise_stub):
        empty, ok = apprise_stub(204), apprise_stub(200)
        assert _send_alert(f"{empty.url} {ok.url}", "t", ["line"]) is True
        assert len(ok.calls) == 1

    def test_url_list_fails_over_in_order(self, apprise_stub):
        """APPRISE_URL may list several URLs: the first is retried once, then the next delivers."""
        own, other, third = apprise_stub(500), apprise_stub(200), apprise_stub(200)
        assert _send_alert(f"{own.url} {other.url} {third.url}", "t", ["line"]) is True
        assert (len(own.calls), len(other.calls), len(third.calls)) == (2, 1, 0)

    def test_every_url_failing_returns_false(self, apprise_stub):
        a, b = apprise_stub(500), apprise_stub(500)
        assert _send_alert(f"{a.url} {b.url}", "t", ["line"]) is False
        assert (len(a.calls), len(b.calls)) == (2, 2)

    def test_no_url_returns_false(self, apprise_stub):
        assert _send_alert("", "t", ["line"]) is False


# ---------------------------------------------------------------------------
# _archive
# ---------------------------------------------------------------------------


class TestArchive:
    def test_needs_no_toggl_credentials(self, monkeypatch, tmp_path):
        monkeypatch.delenv("TOGGL_API_TOKEN", raising=False)
        monkeypatch.delenv("TOGGL_WORKSPACE_ID", raising=False)
        monkeypatch.setenv("TOGGL_DB_PATH", str(tmp_path / "toggl.db"))

        assert _archive().db_path == str(tmp_path / "toggl.db")


# ---------------------------------------------------------------------------
# _alert_if_stale
# ---------------------------------------------------------------------------


class TestAlertIfStale:
    """A sync that stopped completing leaves every report describing old data;
    this meta-alert says so."""

    @staticmethod
    def _archive(tmp_path, synced_hours_ago: float | None) -> TogglArchive:
        archive = TogglArchive(str(tmp_path / "toggl.db"))
        if synced_hours_ago is not None:
            synced = datetime.now(tz=UTC) - timedelta(hours=synced_hours_ago)
            archive.set_meta(LAST_SYNC_KEY, synced.isoformat())
        return archive

    def test_quiet_after_a_recent_sync(self, tmp_path):
        with patch("toggl_insights.alerts._send_alert") as mock_send:
            _alert_if_stale(self._archive(tmp_path, 1), "http://apprise/notify")
        mock_send.assert_not_called()

    def test_alerts_when_never_synced(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ALERT_DRY_RUN", "true")
        archive = self._archive(tmp_path, None)
        with patch("toggl_insights.alerts._send_alert", return_value=True) as mock_send:
            _alert_if_stale(archive, "http://apprise/notify")
        ((_, title, lines),) = (c.args for c in mock_send.call_args_list)
        assert title == "Toggl Insights: archive not synced"
        assert "a sync with Toggl yet" in lines[0]
        assert archive.is_on_cooldown("stale_archive", 0, cooldown_days=5)

    def test_alerts_after_stale_hours(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ALERT_STALE_HOURS", "2")
        archive = self._archive(tmp_path, 3)
        with patch("toggl_insights.alerts._send_alert", return_value=True) as mock_send:
            _alert_if_stale(archive, "http://apprise/notify")
        assert "since" in mock_send.call_args.args[2][0]

    def test_skips_when_on_cooldown(self, tmp_path):
        archive = self._archive(tmp_path, None)
        archive.mark_alerted("stale_archive", [0])
        with patch("toggl_insights.alerts._send_alert") as mock_send:
            _alert_if_stale(archive, "http://apprise/notify")
        mock_send.assert_not_called()

    def test_undelivered_alert_leaves_no_cooldown(self, tmp_path, apprise_stub):
        down = apprise_stub(500)
        archive = self._archive(tmp_path, None)

        _alert_if_stale(archive, down.url)

        assert not archive.is_on_cooldown("stale_archive", 0, cooldown_days=5)


# ---------------------------------------------------------------------------
# _last_completed_iso_week
# ---------------------------------------------------------------------------


class TestLastCompletedIsoWeek:
    def test_monday_returns_previous_week(self):
        # On Monday 2026-06-29 (start of week 27), last completed = week 26
        today = date(2026, 6, 29)
        year, week = _last_completed_iso_week(today)
        assert year == 2026
        assert week == 26

    def test_friday_returns_previous_week(self):
        # On Friday 2026-07-03 (week 27), last completed = week 26
        today = date(2026, 7, 3)
        year, week = _last_completed_iso_week(today)
        assert year == 2026
        assert week == 26

    def test_week_boundary_jan(self):
        # On Mon 2025-01-06 (week 2 of 2025), last completed = week 1
        today = date(2025, 1, 6)
        year, week = _last_completed_iso_week(today)
        assert year == 2025
        assert week == 1


# ---------------------------------------------------------------------------
# _hours_for_week
# ---------------------------------------------------------------------------


class TestHoursForWeek:
    ENTRIES = [
        _entry("2026-06-22T09:00:00Z", 3600),  # Monday W26
        _entry("2026-06-23T10:00:00Z", 7200),  # Tuesday W26
        _entry("2026-06-29T09:00:00Z", 1800),  # Monday W27 (excluded)
        _entry("2026-06-21T08:00:00Z", 3600),  # Sunday W25 (excluded)
    ]

    def test_sums_week26(self):
        total = _hours_for_week(self.ENTRIES, 2026, 26)
        assert abs(total - 3.0) < 0.01  # 1h + 2h

    def test_excludes_other_weeks(self):
        assert _hours_for_week(self.ENTRIES, 2026, 27) == pytest.approx(0.5)

    def test_empty_entries(self):
        assert _hours_for_week([], 2026, 26) == 0.0

    def test_negative_duration_ignored(self):
        entries = [_entry("2026-06-22T09:00:00Z", -1)]  # running timer
        assert _hours_for_week(entries, 2026, 26) == 0.0

    def test_z_suffix_handled(self):
        entries = [_entry("2026-06-22T09:00:00Z", 3600)]
        assert _hours_for_week(entries, 2026, 26) == pytest.approx(1.0)

    def test_offset_suffix_handled(self):
        entries = [_entry("2026-06-22T11:00:00+02:00", 3600)]
        assert _hours_for_week(entries, 2026, 26) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# _rolling_weekly_avg
# ---------------------------------------------------------------------------


class TestRollingWeeklyAvg:
    def test_uniform_entries(self):
        # 10h each week across 6 weeks; avg of last 4 completed = 10h
        entries = []
        # Weeks 22-27 of 2026; today is Monday W27 → last completed = W26
        for week in range(22, 28):
            monday = date.fromisocalendar(2026, week, 1)
            entries.append(_entry(f"{monday}T09:00:00Z", 36000))  # 10h
        today = date(2026, 6, 29)  # Monday W27
        avg = _rolling_weekly_avg(entries, today, weeks=4)
        assert abs(avg - 10.0) < 0.1

    def test_no_entries(self):
        avg = _rolling_weekly_avg([], date(2026, 6, 29), weeks=4)
        assert avg == 0.0


# ---------------------------------------------------------------------------
# _hours_for_month
# ---------------------------------------------------------------------------


class TestHoursForMonth:
    ENTRIES = [
        _entry("2026-06-01T09:00:00Z", 3600),  # June
        _entry("2026-06-30T09:00:00Z", 7200),  # June
        _entry("2026-07-01T09:00:00Z", 1800),  # July (excluded)
        _entry("2026-05-31T09:00:00Z", 3600),  # May (excluded)
    ]

    def test_sums_june(self):
        total = _hours_for_month(self.ENTRIES, 2026, 6)
        assert abs(total - 3.0) < 0.01

    def test_excludes_adjacent_months(self):
        assert _hours_for_month(self.ENTRIES, 2026, 7) == pytest.approx(0.5)

    def test_december_boundary(self):
        entries = [_entry("2026-12-31T09:00:00Z", 3600)]
        assert _hours_for_month(entries, 2026, 12) == pytest.approx(1.0)

    def test_empty(self):
        assert _hours_for_month([], 2026, 6) == 0.0


# ---------------------------------------------------------------------------
# _rolling_monthly_avg
# ---------------------------------------------------------------------------


class TestRollingMonthlyAvg:
    def test_uniform_months(self):
        # 20h each month: Jun, May, Apr = 20h avg
        entries = []
        for month, _day_count in [(4, 30), (5, 31), (6, 30)]:
            entries.append(_entry(f"2026-{month:02d}-15T09:00:00Z", 72000))  # 20h
        today = date(2026, 7, 15)
        avg = _rolling_monthly_avg(entries, today, months=3)
        assert abs(avg - 20.0) < 0.1

    def test_year_boundary(self):
        # Today in Jan 2026 → looks back at Dec 2025, Nov 2025, Oct 2025
        entries = [
            _entry("2025-12-15T09:00:00Z", 36000),
            _entry("2025-11-15T09:00:00Z", 36000),
            _entry("2025-10-15T09:00:00Z", 36000),
        ]
        today = date(2026, 1, 15)
        avg = _rolling_monthly_avg(entries, today, months=3)
        assert abs(avg - 10.0) < 0.1

    def test_empty(self):
        assert _rolling_monthly_avg([], date(2026, 7, 15)) == 0.0


# ---------------------------------------------------------------------------
# run_weekly_digest
# ---------------------------------------------------------------------------


class TestRunWeeklyDigest:
    """Tests for run_weekly_digest() using mocked external dependencies."""

    # W26 of 2026: Mon 2026-06-22 – Sun 2026-06-28
    # Today = Monday 2026-06-29 (W27) → last completed = W26
    _TODAY = date(2026, 6, 29)

    def _make_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("APPRISE_URL", "http://apprise/notify")
        monkeypatch.setenv("TOGGL_DB_PATH", ":memory:")
        monkeypatch.setenv("ALERT_DRY_RUN", "true")

    def _make_mocks(
        self,
        projects: list[dict],
        entries_by_id: dict[int, list[dict]],
        today: date = _TODAY,
    ):
        mock_archive = MagicMock()
        mock_archive.get_projects.return_value = projects
        mock_archive.get_meta.return_value = _JUST_SYNCED
        mock_archive.get_entries.side_effect = lambda pid: entries_by_id.get(pid, [])

        return mock_archive

    def test_sends_correct_lines_when_entries_exist(self, monkeypatch):
        self._make_env(monkeypatch)
        projects = [
            {"id": 1, "name": "Reading"},
            {"id": 2, "name": "Fitness"},
        ]
        entries = {
            1: [{"start": "2026-06-22T09:00:00Z", "duration": 45000}],  # 12.5h W26
            2: [{"start": "2026-06-23T10:00:00Z", "duration": 7200}],  # 2.0h W26
        }
        mock_archive = self._make_mocks(projects, entries)

        sent_calls: list[tuple] = []

        def fake_send(url: str, title: str, lines: list[str]) -> bool:
            sent_calls.append((title, lines))
            return True

        with (
            patch("toggl_insights.alerts.TogglArchive", return_value=mock_archive),
            patch("toggl_insights.alerts.local_today", return_value=self._TODAY),
            patch("toggl_insights.alerts._send_alert", side_effect=fake_send),
        ):
            run_weekly_digest()

        assert len(sent_calls) == 1
        title, lines = sent_calls[0]
        assert title == "Week 22–28 Jun"
        assert any("Reading" in ln and "12.5" in ln for ln in lines)
        assert any("Fitness" in ln and "2.0" in ln for ln in lines)

    def test_skips_send_when_no_entries(self, monkeypatch):
        self._make_env(monkeypatch)
        projects = [{"id": 1, "name": "Reading"}]
        entries: dict[int, list[dict]] = {1: []}
        mock_archive = self._make_mocks(projects, entries)

        sent_calls: list = []

        with (
            patch("toggl_insights.alerts.TogglArchive", return_value=mock_archive),
            patch("toggl_insights.alerts.local_today", return_value=self._TODAY),
            patch("toggl_insights.alerts._send_alert", side_effect=lambda *a, **kw: sent_calls.append(a)),
        ):
            run_weekly_digest()

        assert len(sent_calls) == 0

    def test_checks_the_archive_is_fresh(self, monkeypatch):
        """Wiring check: the digest raises the stale-archive meta-alert first."""
        self._make_env(monkeypatch)
        mock_archive = self._make_mocks(projects=[], entries_by_id={})

        with (
            patch("toggl_insights.alerts.TogglArchive", return_value=mock_archive),
            patch("toggl_insights.alerts.local_today", return_value=self._TODAY),
            patch("toggl_insights.alerts._alert_if_stale") as mock_meta_alert,
        ):
            run_weekly_digest()

        mock_meta_alert.assert_called_once_with(mock_archive, "http://apprise/notify")

    def test_lines_sorted_descending_by_hours(self, monkeypatch):
        self._make_env(monkeypatch)
        projects = [
            {"id": 1, "name": "Alpha"},
            {"id": 2, "name": "Beta"},
            {"id": 3, "name": "Gamma"},
        ]
        entries = {
            1: [{"start": "2026-06-22T09:00:00Z", "duration": 3600}],  # 1.0h
            2: [{"start": "2026-06-22T09:00:00Z", "duration": 36000}],  # 10.0h
            3: [{"start": "2026-06-22T09:00:00Z", "duration": 18000}],  # 5.0h
        }
        mock_archive = self._make_mocks(projects, entries)

        captured_lines: list[str] = []

        def fake_send(url: str, title: str, lines: list[str]) -> bool:
            captured_lines.extend(lines)
            return True

        with (
            patch("toggl_insights.alerts.TogglArchive", return_value=mock_archive),
            patch("toggl_insights.alerts.local_today", return_value=self._TODAY),
            patch("toggl_insights.alerts._send_alert", side_effect=fake_send),
        ):
            run_weekly_digest()

        # Project lines (exclude the total line at the end)
        project_lines = [ln for ln in captured_lines if ln.startswith("•")]
        names_in_order = [ln.split(":")[0].lstrip("• ") for ln in project_lines]
        assert names_in_order == ["Beta", "Gamma", "Alpha"]

    def test_total_line_present(self, monkeypatch):
        self._make_env(monkeypatch)
        projects = [
            {"id": 1, "name": "Reading"},
            {"id": 2, "name": "Fitness"},
        ]
        entries = {
            1: [{"start": "2026-06-22T09:00:00Z", "duration": 7200}],  # 2.0h
            2: [{"start": "2026-06-22T09:00:00Z", "duration": 10800}],  # 3.0h
        }
        mock_archive = self._make_mocks(projects, entries)

        captured_lines: list[str] = []

        def fake_send(url: str, title: str, lines: list[str]) -> bool:
            captured_lines.extend(lines)
            return True

        with (
            patch("toggl_insights.alerts.TogglArchive", return_value=mock_archive),
            patch("toggl_insights.alerts.local_today", return_value=self._TODAY),
            patch("toggl_insights.alerts._send_alert", side_effect=fake_send),
        ):
            run_weekly_digest()

        total_lines = [ln for ln in captured_lines if ln.startswith("Total:")]
        assert len(total_lines) == 1
        assert "5.0" in total_lines[0]


# ---------------------------------------------------------------------------
# Shared harness for the run_* entrypoints
# ---------------------------------------------------------------------------


def _d(description: str, start: str, duration_s: int) -> dict:
    """A described entry, as TogglArchive.get_described_entries returns them."""
    return {"description": description, "start": start, "duration": duration_s}


def _run_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
    fn,
    today: date,
    projects: list[dict] | None = None,
    entries_by_id: dict[int, list[dict]] | None = None,
    described: list[dict] | None = None,
    last_entry: str | None = None,
    on_cooldown: bool = False,
    targets: dict[str, float] | None = None,
    tags: list[dict] | None = None,
    tag_entries: dict[int, list[dict]] | None = None,
    earliest: str | None = None,
) -> tuple[list[tuple[str, list[str]]], MagicMock]:
    """Run an entrypoint against a mocked archive and Apprise; return (sent, archive)."""
    monkeypatch.delenv("TOGGL_API_TOKEN", raising=False)
    monkeypatch.setenv("APPRISE_URL", "http://apprise/notify")
    monkeypatch.delenv("TREND_ALERT_THRESHOLDS", raising=False)
    monkeypatch.setenv("TOGGL_WEEKLY_TARGETS", json.dumps(targets or {}))

    mock_archive = MagicMock()
    mock_archive.get_projects.return_value = projects or []
    mock_archive.get_meta.return_value = _JUST_SYNCED
    mock_archive.get_entries.side_effect = lambda pid: (entries_by_id or {}).get(pid, [])
    mock_archive.get_described_entries.side_effect = lambda since: [e for e in (described or []) if e["start"] >= since]
    mock_archive.get_last_entry_time.return_value = last_entry
    mock_archive.get_earliest_entry_time.return_value = earliest
    mock_archive.is_on_cooldown.return_value = on_cooldown
    mock_archive.get_tags.return_value = tags or []
    mock_archive.get_tag_entries.return_value = tag_entries or {}

    sent: list[tuple[str, list[str]]] = []
    with (
        patch("toggl_insights.alerts.TogglArchive", return_value=mock_archive),
        patch("toggl_insights.alerts.local_today", return_value=today),
        patch("toggl_insights.alerts._send_alert", side_effect=_recorder(sent)),
    ):
        fn()
    return sent, mock_archive


class TestChange:
    def test_no_baseline(self):
        assert _change(0, 0, 0.25) == ""
        assert _change(3, 0, 0.25) == "new"

    def test_negligible_change_is_omitted(self):
        assert _change(10.4, 10, 0.25) == ""

    def test_within_threshold_has_no_arrow(self):
        assert _change(11, 10, 0.25) == "+10%"
        assert _change(8, 10, 0.25) == "-20%"

    def test_beyond_threshold_has_arrow(self):
        assert _change(15, 10, 0.25) == "+50% ↑"
        assert _change(5, 10, 0.25) == "-50% ↓"


class TestLabels:
    def test_week_label_same_month(self):
        assert _week_label(date(2026, 10, 5)) == "5–11 Oct"

    def test_week_label_across_months(self):
        assert _week_label(date(2026, 9, 28)) == "28 Sep – 4 Oct"

    def test_week_label_across_years(self):
        assert _week_label(date(2025, 12, 29)) == "29 Dec 2025 – 4 Jan 2026"

    def test_week_label_with_year(self):
        assert _week_label(date(2026, 10, 5), with_year=True) == "5–11 Oct 2026"
        assert _week_label(date(2026, 9, 28), with_year=True) == "28 Sep – 4 Oct 2026"
        assert _week_label(date(2025, 12, 29), with_year=True) == "29 Dec 2025 – 4 Jan 2026"

    def test_rate_drops_trailing_zero(self):
        assert _rate(2.8) == "2.8"
        assert _rate(18.0) == "18"


class TestShiftMonth:
    def test_back_across_year(self):
        assert _shift_month(2026, 1, -1) == (2025, 12)

    def test_forward_across_year(self):
        assert _shift_month(2026, 11, 2) == (2027, 1)

    def test_back_several(self):
        assert _shift_month(2026, 6, -5) == (2026, 1)


class TestWeeklyDigestFormat:
    # Today = Monday 2026-06-29 → reports W26 (22–28 Jun) vs W22–W25 (25 May – 21 Jun)
    _TODAY = date(2026, 6, 29)
    _PRIOR_WEEKS = ["2026-05-26", "2026-06-02", "2026-06-09", "2026-06-16"]

    def _weekly(self, last_week_secs: int, prior_secs: int) -> list[dict]:
        entries = [_entry(f"{d}T10:00:00Z", prior_secs) for d in self._PRIOR_WEEKS]
        return entries + [_entry("2026-06-23T10:00:00Z", last_week_secs)]

    def test_shows_change_vs_prior_four_weeks(self, monkeypatch):
        projects = [{"id": 1, "name": "Fitness"}, {"id": 2, "name": "Work"}]
        entries = {1: self._weekly(7200, 14400), 2: self._weekly(36000, 34200)}

        sent, _ = _run_entrypoint(monkeypatch, run_weekly_digest, self._TODAY, projects, entries)

        title, lines = sent[0]
        assert title == "Week 22–28 Jun"
        assert "• Fitness: 2.0 h  -50% ↓" in lines
        assert "• Work: 10.0 h  +5%" in lines
        assert "Total: 12.0 h  -11%" in lines
        assert lines[-1] == "% vs average of the previous 4 weeks"

    def test_by_tag_section(self, monkeypatch):
        projects = [{"id": 1, "name": "Fitness"}]
        tag_entries = {
            5: self._weekly(7200, 3600),  # 2.0 h, usually 1.0 h
            6: self._weekly(0, 3600),  # nothing this week: left out
            9: self._weekly(1800, 0),  # a tag without a name in the archive
            0: self._weekly(36000, 0),  # untagged: left out
        }
        sent, _ = _run_entrypoint(
            monkeypatch,
            run_weekly_digest,
            self._TODAY,
            projects,
            {1: self._weekly(7200, 7200)},
            tags=[{"id": 5, "name": "Outdoors"}, {"id": 6, "name": "Screen"}],
            tag_entries=tag_entries,
        )
        lines = sent[0][1]
        start = lines.index("By tag:")
        assert lines[start + 1 : start + 3] == ["• Outdoors: 2.0 h  +100% ↑", "• Tag 9: 0.5 h  new"]
        assert lines[start + 3] == ""

    def test_by_tag_section_skips_ignored_tags(self, monkeypatch):
        monkeypatch.setenv("TOGGL_IGNORED_TAGS", '["to: *"]')
        _, archive = _run_entrypoint(
            monkeypatch,
            run_weekly_digest,
            self._TODAY,
            [{"id": 1, "name": "Fitness"}],
            {1: self._weekly(7200, 7200)},
            tags=[{"id": 5, "name": "gym"}, {"id": 6, "name": "to: Via Roma"}],
        )
        archive.get_tag_entries.assert_called_once_with({6})

    def test_no_by_tag_section_without_tags(self, monkeypatch):
        sent, _ = _run_entrypoint(
            monkeypatch, run_weekly_digest, self._TODAY, [{"id": 1, "name": "Fitness"}], {1: self._weekly(7200, 7200)}
        )
        assert "By tag:" not in sent[0][1]

    def test_target_markers(self, monkeypatch):
        projects = [{"id": 1, "name": "Met"}, {"id": 2, "name": "Missed"}, {"id": 3, "name": "Over"}]
        entries = {1: self._weekly(18000, 18000), 2: self._weekly(3600, 3600), 3: self._weekly(36000, 36000)}
        monkeypatch.setenv("OVER_TARGET_THRESHOLD", "0.5")

        sent, _ = _run_entrypoint(
            monkeypatch, run_weekly_digest, self._TODAY, projects, entries, targets={"1": 5, "2": 5, "3": 5}
        )

        _, lines = sent[0]
        assert "• Met: 5.0 h · target 5.0 h ✓" in lines
        assert "• Missed: 1.0 h · target 5.0 h" in lines
        assert "• Over: 10.0 h · target 5.0 h ⚠ +100%" in lines

    def test_omits_idle_projects(self, monkeypatch):
        projects = [{"id": 1, "name": "Active"}, {"id": 2, "name": "Idle"}]
        entries = {1: self._weekly(3600, 3600), 2: [_entry("2025-01-01T10:00:00Z", 3600)]}

        sent, _ = _run_entrypoint(monkeypatch, run_weekly_digest, self._TODAY, projects, entries)

        _, lines = sent[0]
        assert not any("Idle" in ln for ln in lines)

    def test_recurring_section(self, monkeypatch):
        projects = [{"id": 1, "name": "Fitness"}]
        entries = {1: self._weekly(3600, 3600)}
        yoga_prior = ["05-26", "05-28", "06-02", "06-04", "06-09", "06-11", "06-16", "06-18"]
        described = [_d("Yoga", f"2026-{d}T17:00:00Z", 3600) for d in yoga_prior]
        described += [
            _d("Yoga", "2026-06-22T17:00:00Z", 3300),  # 55m
            _d("Yoga", "2026-06-24T17:00:00Z", 6000),  # 1h 40m
            _d("Yoga", "2026-06-26T17:00:00Z", 4200),  # 1h 10m
        ]
        described += [_d("Spanish", f"2026-{d}T07:00:00Z", 1800) for d in ("05-27", "06-03", "06-10", "06-17")]
        described += [_d("Some documentary", "2026-06-23T20:00:00Z", 6000)]  # one-off: never recurring

        sent, _ = _run_entrypoint(monkeypatch, run_weekly_digest, self._TODAY, projects, entries, described)

        _, lines = sent[0]
        start = lines.index("Recurring:")
        assert lines[start + 1 : start + 3] == [
            "• Yoga: 3× · avg 1h 15m (usually 2×/wk · 1h 00m)",
            "• Spanish: none (usually 1×/wk)",
        ]
        assert not any("Some documentary" in ln for ln in lines)

    def test_same_week_a_year_ago(self, monkeypatch):
        # 22 Jun 2025 is a Sunday, so the week a year ago starts Mon 23 Jun 2025.
        projects = [{"id": 1, "name": "Fitness"}, {"id": 2, "name": "Old", "active": False}]
        entries = {
            1: [*self._weekly(7200, 7200), _entry("2025-06-24T10:00:00Z", 10800)],
            2: [_entry("2025-06-25T10:00:00Z", 5400), _entry("2025-06-30T10:00:00Z", 3600)],
        }

        sent, archive = _run_entrypoint(monkeypatch, run_weekly_digest, self._TODAY, projects, entries)

        lines = sent[0][1]
        start = lines.index("A year ago (23–29 Jun 2025):")
        assert lines[start:] == [
            "A year ago (23–29 Jun 2025):",
            "• Fitness: 3.0 h",
            "• Old: 1.5 h",
            "Total: 4.5 h",
            "",
            "% vs average of the previous 4 weeks",
        ]
        archive.get_projects.assert_any_call(include_archived=True)

    def test_no_year_ago_block_when_nothing_then(self, monkeypatch):
        projects = [{"id": 1, "name": "Fitness"}]
        entries = {1: self._weekly(7200, 7200)}

        sent, _ = _run_entrypoint(monkeypatch, run_weekly_digest, self._TODAY, projects, entries)

        assert not any(line.startswith("A year ago") for line in sent[0][1])


class TestRunMonthlyReport:
    # Today = 2026-07-01 → reports June; sparklines cover Jan–Jun
    _TODAY = date(2026, 7, 1)

    def test_hours_and_recurring(self, monkeypatch):
        projects = [{"id": 1, "name": "Fitness"}]
        hours = [_entry(f"2026-{m:02d}-15T10:00:00Z", 18000) for m in range(1, 6)]  # 5h Jan–May
        hours.append(_entry("2026-06-15T10:00:00Z", 36000))  # 10h June
        yoga = [_d("Yoga", f"2026-{m:02d}-{d:02d}T10:00:00Z", 3600) for m in (1, 2, 3) for d in (5, 20)]
        yoga += [_d("Yoga", f"2026-{m:02d}-{d:02d}T10:00:00Z", 4500) for m in (4, 5, 6) for d in (3, 10, 17, 24)]

        sent, _ = _run_entrypoint(monkeypatch, run_monthly_report, self._TODAY, projects, {1: hours}, yoga)

        title, lines = sent[0]
        assert title == "June 2026"
        assert "• Fitness: 10.0 h  +100% ↑  ▅▅▅▅▅█" in lines
        assert "Total: 10.0 h  +100% ↑  ▅▅▅▅▅█" in lines
        assert "• Yoga: 4× (0.9/wk)  ▄▅▄███ · avg 1h 15m" in lines
        assert lines[-1] == "% vs average of the previous 3 months · bars = last 6 months"

    def test_skips_when_month_empty(self, monkeypatch):
        projects = [{"id": 1, "name": "Fitness"}]
        sent, _ = _run_entrypoint(monkeypatch, run_monthly_report, self._TODAY, projects, {1: []})
        assert sent == []

    def test_by_tag_section_vs_the_three_months_before(self, monkeypatch):
        hours = [_entry(f"2026-{m:02d}-15T10:00:00Z", 7200) for m in (3, 4, 5)] + [_entry("2026-06-15T10:00:00Z", 3600)]
        sent, _ = _run_entrypoint(
            monkeypatch,
            run_monthly_report,
            self._TODAY,
            [{"id": 1, "name": "Fitness"}],
            {1: hours},
            tags=[{"id": 5, "name": "Outdoors"}],
            tag_entries={5: hours},
        )
        lines = sent[0][1]
        assert lines[lines.index("By tag:") + 1] == "• Outdoors: 1.0 h  -50% ↓"

    def test_checks_the_archive_is_fresh(self, monkeypatch):
        with patch("toggl_insights.alerts._alert_if_stale") as mock_meta_alert:
            _run_entrypoint(monkeypatch, run_monthly_report, self._TODAY, projects=[])
        mock_meta_alert.assert_called_once()

    def test_includes_no_project_time(self, monkeypatch):
        projects = [{"id": 0, "name": "No project", "color": ""}]
        sent, _ = _run_entrypoint(
            monkeypatch,
            run_monthly_report,
            self._TODAY,
            projects=projects,
            entries_by_id={0: [{"start": "2026-06-04T10:00:00Z", "duration": 7200}]},
        )
        assert any("No project: 2.0 h" in line for line in sent[0][1])


class TestRunSessionGapAlerts:
    _TODAY = date(2026, 6, 29)

    @staticmethod
    def _yoga_until_jun_22() -> list[dict]:
        """Mon/Wed/Fri from 11 May, last session Mon 22 Jun: 19 active days in 8 weeks
        → usual interval ~3 days → lapse after 6."""
        days = [date(2026, 5, 11) + timedelta(days=offset) for offset in range(0, 42) if offset % 7 in (0, 2, 4)]
        days.append(date(2026, 6, 22))
        return [_d("Yoga", f"{d}T17:00:00Z", 3600) for d in days]

    @staticmethod
    def _spanish_recent() -> list[dict]:
        return [_d("Spanish", f"2026-{d}T07:00:00Z", 1800) for d in ("06-06", "06-13", "06-20", "06-27")]

    def test_alerts_only_on_lapsed_routines(self, monkeypatch):
        described = self._yoga_until_jun_22() + self._spanish_recent()

        sent, archive = _run_entrypoint(
            monkeypatch, run_session_gap_alerts, self._TODAY, described=described, last_entry="2026-06-28T09:00:00Z"
        )

        title, lines = sent[0]
        assert title == "Lapsed routines"
        assert lines == ["Yoga: 7 days since last time (Mon 22 Jun), usually every 3 days"]
        archive.mark_alerted.assert_called_once_with("session_gap:Yoga", [0])

    def test_not_lapsed_within_usual_interval(self, monkeypatch):
        sent, _ = _run_entrypoint(
            monkeypatch,
            run_session_gap_alerts,
            date(2026, 6, 26),
            described=self._yoga_until_jun_22(),
            last_entry="2026-06-25T09:00:00Z",
        )
        assert sent == []

    def test_respects_cooldown(self, monkeypatch):
        sent, archive = _run_entrypoint(
            monkeypatch, run_session_gap_alerts, self._TODAY, described=self._yoga_until_jun_22(), on_cooldown=True
        )
        assert sent == []
        archive.is_on_cooldown.assert_called_once_with("session_gap:Yoga", 0, 5)

    def test_ignored_descriptions(self, monkeypatch):
        monkeypatch.setenv("TOGGL_IGNORED_DESCRIPTIONS", '["Yoga"]')
        sent, _ = _run_entrypoint(monkeypatch, run_session_gap_alerts, self._TODAY, described=self._yoga_until_jun_22())
        assert sent == []

    def test_nothing_tracked_collapses_to_sync_warning(self, monkeypatch):
        sent, _ = _run_entrypoint(
            monkeypatch,
            run_session_gap_alerts,
            self._TODAY,
            described=self._yoga_until_jun_22(),
            last_entry="2026-06-22T17:00:00Z",
        )
        assert sent[0][1] == [
            "⚠ Nothing tracked at all since 22 Jun (1 routine overdue) — is the dashboard sync stuck?"
        ]

    def test_no_recurring_activities(self, monkeypatch):
        sent, _ = _run_entrypoint(monkeypatch, run_session_gap_alerts, self._TODAY, described=[])
        assert sent == []


class TestYearAgoMonday:
    def test_already_a_monday(self):
        assert _year_ago_monday(date(2026, 12, 1)) == date(2025, 12, 1)

    def test_back_to_the_nearest_monday(self):
        assert _year_ago_monday(date(2026, 12, 4)) == date(2025, 12, 1)  # Thu

    def test_forward_to_the_nearest_monday(self):
        assert _year_ago_monday(date(2026, 12, 5)) == date(2025, 12, 8)  # Fri
        assert _year_ago_monday(date(2026, 11, 30)) == date(2025, 12, 1)  # Sun

    def test_29_february(self):
        assert _year_ago_monday(date(2028, 2, 29)) == date(2027, 3, 1)  # 28 Feb 2027 is a Sunday

    def test_several_years_back(self):
        assert _year_ago_monday(date(2026, 11, 30), years=2) == date(2024, 12, 2)
        assert _year_ago_monday(date(2026, 11, 30), years=3) == date(2023, 11, 27)


class TestRunYearAgo:
    # Today = Monday 30 Nov 2026 → this week a year ago is 1–7 Dec 2025.
    _TODAY = date(2026, 11, 30)
    _RECENT_WEEKS = ["2026-11-03", "2026-11-10", "2026-11-17", "2026-11-24"]

    def _run(self, monkeypatch, projects=None, entries=None, described=None, earliest="2024-01-01T09:00:00Z"):
        return _run_entrypoint(
            monkeypatch,
            run_year_ago,
            self._TODAY,
            projects or [{"id": 1, "name": "Fitness"}],
            entries or {},
            described=described or [],
            earliest=earliest,
        )

    def test_projects_against_now(self, monkeypatch):
        projects = [
            {"id": 1, "name": "Fitness"},
            {"id": 2, "name": "Moving house", "active": False},
            {"id": 3, "name": "Work"},
        ]
        entries = {
            1: [_entry("2025-12-02T10:00:00Z", 7200), *[_entry(f"{d}T10:00:00Z", 3600) for d in self._RECENT_WEEKS]],
            2: [_entry("2025-12-03T10:00:00Z", 34200)],
            3: [_entry(f"{d}T10:00:00Z", 3600) for d in self._RECENT_WEEKS],
        }

        sent, archive = self._run(monkeypatch, projects, entries)

        assert sent == [
            (
                "This week a year ago",
                ["1–7 Dec 2025:", "• Moving house: 9.5 h (now none)", "• Fitness: 2.0 h (now 1.0 h/wk)"],
            )
        ]
        archive.get_projects.assert_called_with(include_archived=True)

    def test_activities_with_marks(self, monkeypatch):
        described = [
            # A routine then, last tracked in March: since dropped.
            *[_d("Spanish", f"{d}T18:00:00Z", 1800) for d in ["2025-11-04", "2025-11-11", "2025-11-18", "2025-11-25"]],
            _d("Spanish", "2025-12-02T18:00:00Z", 1800),
            _d("Spanish", "2025-12-04T18:00:00Z", 3600),
            _d("Spanish", "2026-03-14T18:00:00Z", 1800),
            # First tracked that week, and kept up for 4 weeks: first time.
            *[
                _d("Bouldering", f"{d}T19:00:00Z", 4500)
                for d in ["2025-12-02", "2025-12-09", "2025-12-16", "2025-12-23"]
            ],
            # A one-off: no mark.
            _d("Dentist", "2025-12-03T09:00:00Z", 2700),
            # Ignored.
            _d("Break", "2025-12-03T12:00:00Z", 9000),
        ]
        monkeypatch.setenv("TOGGL_IGNORED_DESCRIPTIONS", '["Break"]')

        sent, _ = self._run(monkeypatch, entries={1: [_entry("2025-12-02T10:00:00Z", 3600)]}, described=described)

        assert sent[0][1][2:] == [
            "Activities:",
            "• Spanish: 2× · 1h 30m · since dropped, last 14 Mar",
            "• Bouldering: 1× · 1h 15m · first time",
            "• Dentist: 1× · 45m",
        ]

    def test_no_first_time_near_the_archive_start(self, monkeypatch):
        described = [
            _d("Bouldering", f"{d}T19:00:00Z", 5400) for d in ["2025-12-02", "2025-12-09", "2025-12-16", "2025-12-23"]
        ]

        sent, _ = self._run(
            monkeypatch,
            entries={1: [_entry("2025-12-02T19:00:00Z", 5400)]},
            described=described,
            earliest="2025-11-01T09:00:00Z",
        )

        assert sent[0][1][-1] == "• Bouldering: 1× · 1h 30m"

    def test_top_activities_keep_marked_ones(self, monkeypatch):
        described = [_d(f"Task {i}", "2025-12-02T09:00:00Z", (20 - i) * 600) for i in range(10)]
        described += [
            _d("Bouldering", f"{d}T19:00:00Z", 300) for d in ["2025-12-02", "2025-12-09", "2025-12-16", "2025-12-23"]
        ]

        sent, _ = self._run(monkeypatch, entries={1: [_entry("2025-12-02T09:00:00Z", 3600)]}, described=described)

        activities = sent[0][1][sent[0][1].index("Activities:") + 1 :]
        assert [line.split(":")[0] for line in activities] == [*[f"• Task {i}" for i in range(8)], "• Bouldering"]
        assert activities[-1] == "• Bouldering: 1× · 5m · first time"

    def test_several_years_skip_empty_ones(self, monkeypatch):
        entries = {1: [_entry("2025-12-02T10:00:00Z", 3600), _entry("2023-11-28T10:00:00Z", 7200)]}

        sent, _ = self._run(monkeypatch, entries=entries, earliest="2023-01-01T09:00:00Z")

        assert sent == [
            (
                "This week in past years",
                [
                    "1–7 Dec 2025:",
                    "• Fitness: 1.0 h (now none)",
                    "",
                    "27 Nov – 3 Dec 2023:",
                    "• Fitness: 2.0 h (now none)",
                ],
            )
        ]

    def test_only_an_older_year(self, monkeypatch):
        sent, _ = self._run(monkeypatch, entries={1: [_entry("2024-12-03T10:00:00Z", 3600)]})

        assert sent[0][0] == "This week in past years"
        assert sent[0][1][0] == "2–8 Dec 2024:"

    def test_nothing_then(self, monkeypatch):
        sent, _ = self._run(monkeypatch, entries={1: [_entry("2025-06-03T10:00:00Z", 3600)]})
        assert sent == []

    def test_empty_archive(self, monkeypatch):
        sent, _ = self._run(monkeypatch, earliest=None)
        assert sent == []


class TestEntrypointDispatch:
    @pytest.mark.parametrize("argv", [[], ["--midweek"], ["--digest", "--monthly"]])
    def test_rejects_missing_or_unknown_flags(self, argv):
        result = subprocess.run(
            [sys.executable, "-m", "toggl_insights.alerts", *argv],
            capture_output=True,
            text=True,
            env={**os.environ, "APPRISE_URL": ""},
        )
        assert result.returncode != 0
        assert "usage: toggl-alerts" in result.stderr

    def test_year_ago_flag(self):
        assert alerts._ENTRYPOINTS["--year-ago"] is run_year_ago

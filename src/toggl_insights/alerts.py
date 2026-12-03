"""Scheduled Apprise notifications: periodic aggregate reports, a look back and one nudge.

Usage:
    toggl-alerts --digest       # weekly digest of the last completed ISO week (run Monday morning)
    toggl-alerts --monthly      # monthly report of the last completed month (run on the 1st)
    toggl-alerts --year-ago     # the week ahead in past years (run Monday morning)
    toggl-alerts --session-gap  # nudge when a recurring activity has lapsed (run daily)
"""

import calendar
import logging
import os
import sys
import urllib.parse
from datetime import UTC, date, datetime, timedelta

import apprise
from dotenv import load_dotenv

from toggl_insights.toggl import (
    CURRENT_ROUTINE,
    LAST_SYNC_KEY,
    NO_TAG_ID,
    REPORT_ROUTINES,
    TogglArchive,
    entry_day,
    format_duration,
    ignored_tag_ids,
    load_ignored_descriptions,
    local_today,
    local_tz,
    number_map_env,
    parse_iso,
    recurring_descriptions,
    session_stats,
    sparkline,
)

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)


def _hours_between(entries: list[dict], start: date, end: date) -> float:
    """Hours of the entries that started on days start..end (end excluded)."""
    return round(sum(max(e.get("duration", 0), 0) for e in entries if start <= entry_day(e) < end) / 3600, 4)


def _hours_for_week(entries: list[dict], iso_year: int, iso_week: int) -> float:
    """Sum hours for entries that fall within the given ISO week."""
    week_start = date.fromisocalendar(iso_year, iso_week, 1)
    return _hours_between(entries, week_start, week_start + timedelta(days=7))


def _last_completed_iso_week(today: date) -> tuple[int, int]:
    """Return (iso_year, iso_week) of the most recently completed ISO week."""
    # 'last week' = the ISO week that ended last Sunday
    last_monday = today - timedelta(days=today.weekday() + 7)
    iso = last_monday.isocalendar()
    return iso.year, iso.week


def _rolling_weekly_avg(entries: list[dict], today: date, weeks: int = 4) -> float:
    """Return the average weekly hours over the last `weeks` completed weeks."""
    last_year, last_week = _last_completed_iso_week(today)
    week_hours: list[float] = []
    ref_year, ref_week = last_year, last_week
    for _ in range(weeks):
        week_hours.append(_hours_for_week(entries, ref_year, ref_week))
        prev_monday = date.fromisocalendar(ref_year, ref_week, 1) - timedelta(weeks=1)
        iso = prev_monday.isocalendar()
        ref_year, ref_week = iso.year, iso.week
    return sum(week_hours) / len(week_hours) if week_hours else 0.0


def _hours_for_month(entries: list[dict], year: int, month: int) -> float:
    """Sum hours for entries that fall within the given calendar month."""
    return _hours_between(entries, date(year, month, 1), date(*_shift_month(year, month, 1), 1))


def _rolling_monthly_avg(entries: list[dict], today: date, months: int = 3) -> float:
    """Return the average monthly hours over the last `months` completed months."""
    month_hours: list[float] = []
    year, month = today.year, today.month
    for _ in range(months):
        month -= 1
        if month == 0:
            month = 12
            year -= 1
        month_hours.append(_hours_for_month(entries, year, month))
    return sum(month_hours) / len(month_hours) if month_hours else 0.0


# Seconds the Apprise POST may wait to connect and for each read. Generous
# because the path to a fallback Apprise server may cross a VPN link that
# goes cold between infrequent alert runs.
_APPRISE_TIMEOUT = float(os.environ.get("APPRISE_TIMEOUT", "15"))
# Seconds before the one retry of an Apprise URL.
_APPRISE_RETRY_WAIT_SECONDS = 1


def _apprise_api_url(url: str, timeout: float) -> str:
    """The apprise library's URL for an Apprise API endpoint, http(s)://host:port/notify/<key>.

    JSON to /notify/<key> (version=1), as Apprise API expects, with one retry
    and `timeout` for both the connect and each read. Any query on the URL is
    dropped."""
    parsed = urllib.parse.urlsplit(url)
    scheme = "apprises" if parsed.scheme == "https" else "apprise"
    prefix, _, key = parsed.path.rpartition("/notify/")
    path = f"{prefix.strip('/')}/{key}".lstrip("/")
    return (
        f"{scheme}://{parsed.netloc}/{path}?method=json&version=1"
        f"&retry=1&wait={_APPRISE_RETRY_WAIT_SECONDS}&cto={timeout:g}&rto={timeout:g}"
    )


def _notify(apprise_url: str, title: str, body: str) -> bool:
    """Send one info notification and return whether it was delivered.

    apprise_url holds one Apprise API URL or several separated by whitespace.
    Each is its own apprise priority group, so they are tried in order: the
    first that delivers wins, and each is retried once before the next. No URL
    returns False. The body goes out without a format, as plain text. apprise
    logs failures; it never raises."""
    notifier = apprise.Apprise()
    for priority, url in enumerate(apprise_url.split(), start=1):
        notifier.add(_apprise_api_url(url, _APPRISE_TIMEOUT), tag=f"{priority}:alert")
    if not len(notifier):
        return False
    return bool(notifier.notify(title=title, body=body, notify_type="info", tag="alert"))


def _archive() -> TogglArchive:
    """The archive the dashboard's background thread keeps in line with Toggl
    (shared through the toggl-insights-data PVC). Alerts only read it: they
    never call Toggl, so they spend none of its quota and need no token."""
    return TogglArchive(os.environ.get("TOGGL_DB_PATH", "/data/toggl.db"))


def _is_dry_run() -> bool:
    return os.environ.get("ALERT_DRY_RUN", "").lower() in ("1", "true", "yes")


def _send_alert(apprise_url: str, title: str, lines: list[str]) -> bool:
    """POST alert to Apprise. Returns True on success. Logs only if ALERT_DRY_RUN is set."""
    if _is_dry_run():
        logger.info("DRY RUN — would send '%s':\n%s", title, "\n".join(lines))
        return True  # treat as success so cooldowns are still updated
    # _notify tries each URL in APPRISE_URL in order (each retried once) and
    # never raises; apprise logs the failures.
    if _notify(apprise_url, title, "\n".join(lines)):
        logger.info("Alert sent successfully.")
        return True
    logger.error("Failed to send Apprise alert %r", title)
    return False


def _alert_if_stale(archive: TogglArchive, apprise_url: str) -> None:
    """Meta-alert when no sync with Toggl has completed for ALERT_STALE_HOURS
    (default 6). An expired token, a wrong workspace ID, a Toggl outage or a
    stopped dashboard all leave the archive unchanged, and every report then
    describes old data without saying so.

    project_id 0 is a sentinel reserved for alerts not tied to one project.
    """
    stale_after = timedelta(hours=float(os.environ.get("ALERT_STALE_HOURS") or 6))
    synced = archive.get_meta(LAST_SYNC_KEY)
    if synced and datetime.now(tz=UTC) - datetime.fromisoformat(synced) < stale_after:
        return
    cooldown_days = int(os.environ.get("ALERT_COOLDOWN_DAYS", "5"))
    if archive.is_on_cooldown("stale_archive", 0, cooldown_days):
        logger.info("Skipping stale-archive alert — on cooldown (%dd)", cooldown_days)
        return

    if synced:
        at = datetime.fromisoformat(synced).astimezone(local_tz())
        since = f"since {_day_month(at.date())} {at:%H:%M}"
    else:
        since = "yet"
    lines = [
        f"The archive hasn't completed a sync with Toggl {since}. Check the dashboard's "
        "log, the API token and the workspace ID: until then reports describe old data.",
    ]
    if _send_alert(apprise_url, "Toggl Insights: archive not synced", lines):
        archive.mark_alerted("stale_archive", [0])


def _projects(archive: TogglArchive, apprise_url: str, include_archived: bool = False) -> list[dict]:
    """The archive's projects, after raising the stale-archive meta-alert if due."""
    _alert_if_stale(archive, apprise_url)
    projects = archive.get_projects(include_archived=include_archived)
    if not projects:
        logger.warning("No projects in the archive.")
    return projects


# Changes smaller than this are left out of messages entirely — "+2%" is noise.
_NOISE_THRESHOLD = 0.05


def _change(current: float, baseline: float, threshold: float) -> str:
    """Change vs baseline as e.g. "-38% ↓": empty when negligible, arrow only beyond threshold."""
    if baseline == 0:
        return "new" if current > 0 else ""
    change = (current - baseline) / baseline
    if abs(change) < _NOISE_THRESHOLD:
        return ""
    text = f"{change * 100:+.0f}%"
    if abs(change) > threshold:
        text += " ↑" if change > 0 else " ↓"
    return text


def _join(*parts: str) -> str:
    """Join the non-empty message fragments with a double space."""
    return "  ".join(p for p in parts if p)


def _rate(value: float) -> str:
    """1 decimal, without a trailing .0 (2.8, 18)."""
    return f"{value:.1f}".removesuffix(".0")


def _day_month(d: date) -> str:
    return f"{d.day} {d:%b}"


def _week_label(week_start: date, with_year: bool = False) -> str:
    """Week range label: 5–11 Oct, 29 Sep – 5 Oct, or 29 Dec 2025 – 4 Jan 2026.
    with_year adds the year to the first two forms (5–11 Oct 2025)."""
    week_end = week_start + timedelta(days=6)
    if week_start.year != week_end.year:
        return f"{_day_month(week_start)} {week_start.year} – {_day_month(week_end)} {week_end.year}"
    year = f" {week_end.year}" if with_year else ""
    if week_start.month != week_end.month:
        return f"{_day_month(week_start)} – {_day_month(week_end)}{year}"
    return f"{week_start.day}–{_day_month(week_end)}{year}"


def _year_ago_monday(day: date, years: int = 1) -> date:
    """The Monday nearest the same date `years` before `day` (29 Feb counts as
    28 Feb): weekdays line up, and the dates drift at most 3 days however far
    back, where a 52-week shift drifts a day or so a year."""
    try:
        anchor = day.replace(year=day.year - years)
    except ValueError:
        anchor = day.replace(year=day.year - years, day=28)
    weekday = anchor.weekday()
    return anchor - timedelta(days=weekday) if weekday <= 3 else anchor + timedelta(days=7 - weekday)


def _hours_by_project(
    project_entries: list[tuple[str, list[dict]]], start: date, end: date
) -> list[tuple[str, float, list[dict]]]:
    """(name, hours, entries) of the projects with hours on days start..end (end
    excluded), most hours first."""
    rows = [(name, _hours_between(entries, start, end), entries) for name, entries in project_entries]
    return sorted((r for r in rows if r[1]), key=lambda r: (-r[1], r[0]))


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _sessions_in(entries: list[dict], start: date, end: date) -> list[dict]:
    """Entries whose local start date falls in [start, end)."""
    return [e for e in entries if start <= entry_day(e) < end]


def _per_week(count: int, start: date, end: date) -> float:
    return count / ((end - start).days / 7)


# Most tags a report lists, by hours.
_TOP_TAGS = 8


def _tag_lines(
    archive: TogglArchive, period: tuple[date, date], baseline: list[tuple[date, date]], threshold: float
) -> list[str]:
    """Hours per tag in the period, against their average over the baseline
    periods: the _TOP_TAGS tags with the most hours, untagged time left out.
    Empty when nothing in the period is tagged. TOGGL_IGNORED_TAGS are left out."""
    tags = archive.get_tags()
    names = {t["id"]: t["name"] for t in tags}
    rows = []
    for tag_id, entries in archive.get_tag_entries(ignored_tag_ids(tags)).items():
        hours = _hours_between(entries, *period)
        if tag_id == NO_TAG_ID or not hours:
            continue
        avg = sum(_hours_between(entries, start, end) for start, end in baseline) / len(baseline)
        rows.append((hours, names.get(tag_id, f"Tag {tag_id}"), avg))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [_join(f"• {name}: {hours:.1f} h", _change(hours, avg, threshold)) for hours, name, avg in rows[:_TOP_TAGS]]


def _recurring_entries(
    archive: TogglArchive, today: date, windows: tuple[tuple[int, int], ...], since: date
) -> dict[str, list[dict]]:
    """Recurring descriptions (most frequent first) → their entries since `since`."""
    entries = archive.get_described_entries(since=since.isoformat())
    by_description: dict[str, list[dict]] = {d: [] for d in recurring_descriptions(entries, today, windows)}
    for entry in entries:
        if entry["description"] in by_description:
            by_description[entry["description"]].append(entry)
    return by_description


# ---------------------------------------------------------------------------
# Weekly digest
# ---------------------------------------------------------------------------


def _target_suffix(hours: float, target: float, over_threshold: float) -> str:
    """Target marker for a digest line: ✓ when met, ⚠ when exceeded by more than over_threshold."""
    suffix = f" · target {target:.1f} h"
    if hours > target * (1.0 + over_threshold):
        suffix += f" ⚠ +{(hours - target) / target * 100:.0f}%"
    elif hours >= target:
        suffix += " ✓"
    return suffix


def _digest_recurring_lines(by_description: dict[str, list[dict]], week_start: date) -> list[str]:
    """One line per recurring description: the week's count and average length,
    against its usual rate/length over the 4 weeks before."""
    week_end = week_start + timedelta(days=7)
    prior_start = week_start - timedelta(weeks=4)
    lines = []
    for description, entries in by_description.items():
        week = session_stats(_sessions_in(entries, week_start, week_end))
        prior = session_stats(_sessions_in(entries, prior_start, week_start))
        usual_rate = f"usually {_rate(prior['count'] / 4)}×/wk" if prior["count"] else ""
        if week["count"] == 0:
            line = f"• {description}: none" + (f" ({usual_rate})" if usual_rate else "")
        else:
            line = f"• {description}: {week['count']}× · avg {format_duration(week['avg_secs'])}"
            if usual_rate:
                line += f" ({usual_rate} · {format_duration(prior['avg_secs'])})"
        logger.info("Recurring — %s", line)
        lines.append(line)
    return lines


def _digest_year_ago_lines(archive: TogglArchive, week_start: date) -> list[str]:
    """The same week a year earlier: hours per project, archived ones included,
    and the total. Empty when nothing was tracked then."""
    start = _year_ago_monday(week_start)
    projects = archive.get_projects(include_archived=True)
    rows = _hours_by_project(
        [(p["name"], archive.get_entries(p["id"])) for p in projects], start, start + timedelta(days=7)
    )
    if not rows:
        return []
    return [
        f"A year ago ({_week_label(start, with_year=True)}):",
        *[f"• {name}: {hours:.1f} h" for name, hours, _ in rows],
        f"Total: {sum(r[1] for r in rows):.1f} h",
    ]


def run_weekly_digest() -> None:
    """Summarise the last completed ISO week: hours per project against the 4 weeks
    before it and any weekly target, plus every recurring activity.

    Run it on Monday morning — "last completed week" is the one that ended on
    the most recent Sunday *before* today, so a Sunday run would report a week
    that's already 8 days stale.
    """
    apprise_url = os.environ["APPRISE_URL"]
    threshold = float(os.environ.get("TREND_ALERT_THRESHOLD", "0.25"))
    over_threshold = float(os.environ.get("OVER_TARGET_THRESHOLD", "0.5"))

    archive = _archive()
    today = local_today()

    projects = _projects(archive, apprise_url)
    if not projects:
        return

    last_year, last_week = _last_completed_iso_week(today)
    week_start = date.fromisocalendar(last_year, last_week, 1)
    per_thresholds = number_map_env("TREND_ALERT_THRESHOLDS")
    targets = number_map_env("TOGGL_WEEKLY_TARGETS")

    # (hours, 4-week avg before it, line)
    rows: list[tuple[float, float, str]] = []
    for project in projects:
        project_id = project["id"]
        entries = archive.get_entries(project_id)
        hours = _hours_for_week(entries, last_year, last_week)
        # Shifting "today" back a week makes the rolling window end the week
        # *before* last_week, so last_week is compared against the 4 before it.
        avg = _rolling_weekly_avg(entries, today - timedelta(weeks=1), weeks=4)
        target = targets.get(str(project_id))
        if hours == 0 and avg == 0 and target is None:
            continue
        change = _change(hours, avg, per_thresholds.get(str(project_id), threshold))
        line = _join(f"• {project['name']}: {hours:.1f} h", change)
        if target is not None:
            line += _target_suffix(hours, target, over_threshold)
        rows.append((hours, avg, line))
        logger.info("%s: %.1fh in W%d %d (avg %.1fh)", project["name"], hours, last_week, last_year, avg)

    total = sum(r[0] for r in rows)
    if total == 0.0:
        logger.info("No entries for W%d %d — skipping digest.", last_week, last_year)
        return

    rows.sort(key=lambda r: r[0], reverse=True)
    lines = [r[2] for r in rows]
    lines.append(_join(f"Total: {total:.1f} h", _change(total, sum(r[1] for r in rows), threshold)))

    week_end = week_start + timedelta(days=7)
    prior_weeks = [(week_start - timedelta(weeks=k), week_start - timedelta(weeks=k - 1)) for k in range(1, 5)]
    tag_lines = _tag_lines(archive, (week_start, week_end), prior_weeks, threshold)
    if tag_lines:
        lines += ["", "By tag:", *tag_lines]

    # Detected as of the reported week, so the week's own entries don't decide it.
    recurring = _recurring_entries(
        archive, week_end - timedelta(days=1), REPORT_ROUTINES, since=week_end - timedelta(weeks=26)
    )
    if recurring:
        lines += ["", "Recurring:", *_digest_recurring_lines(recurring, week_start)]
    year_ago = _digest_year_ago_lines(archive, week_start)
    if year_ago:
        lines += ["", *year_ago]
    lines += ["", "% vs average of the previous 4 weeks"]

    _send_alert(apprise_url, f"Week {_week_label(week_start)}", lines)


# ---------------------------------------------------------------------------
# Monthly report
# ---------------------------------------------------------------------------

_SPARK_MONTHS = 6


def _monthly_recurring_lines(
    by_description: dict[str, list[dict]], months: list[tuple[date, date]], threshold: float
) -> list[str]:
    """One line per recurring description: the month's count and weekly rate, a
    6-month sparkline of that rate, and average length vs the 3 months before."""
    month_start, month_end = months[-1]
    prior_start = months[-4][0]
    lines = []
    for description, entries in by_description.items():
        rates = [_per_week(len(_sessions_in(entries, s, e)), s, e) for s, e in months]
        month = session_stats(_sessions_in(entries, month_start, month_end))
        prior = session_stats(_sessions_in(entries, prior_start, month_start))
        if month["count"] == 0:
            line = _join(f"• {description}: none", sparkline(rates))
        else:
            avg_change = _change(month["avg_secs"], prior.get("avg_secs", 0), threshold) if prior["count"] else ""
            line = _join(
                f"• {description}: {month['count']}× ({_rate(rates[-1])}/wk)",
                f"{sparkline(rates)} · avg {format_duration(month['avg_secs'])}",
                avg_change,
            )
        logger.info("Recurring — %s", line)
        lines.append(line)
    return lines


def run_monthly_report() -> None:
    """Summarise the last completed month: hours per project against the 3 months
    before it with a 6-month sparkline, plus every recurring activity's rate and
    length. Run on the 1st."""
    apprise_url = os.environ["APPRISE_URL"]
    threshold = float(os.environ.get("TREND_ALERT_THRESHOLD", "0.25"))

    archive = _archive()
    today = local_today()

    projects = _projects(archive, apprise_url)
    if not projects:
        return

    year, month = _shift_month(today.year, today.month, -1)
    month_start = date(year, month, 1)
    # [(start, end)] for the last 6 months, oldest first, ending with the reported one
    months = []
    for back in range(_SPARK_MONTHS - 1, -1, -1):
        y, m = _shift_month(year, month, -back)
        ny, nm = _shift_month(y, m, 1)
        months.append((date(y, m, 1), date(ny, nm, 1)))
    per_thresholds = number_map_env("TREND_ALERT_THRESHOLDS")

    # (hours, 3-mo avg before it, line, per-month hours)
    rows: list[tuple[float, float, str, list[float]]] = []
    for project in projects:
        project_id = project["id"]
        entries = archive.get_entries(project_id)
        monthly = [_hours_for_month(entries, s.year, s.month) for s, _ in months]
        hours = monthly[-1]
        avg = _rolling_monthly_avg(entries, month_start, months=3)
        if hours == 0 and avg == 0:
            continue
        change = _change(hours, avg, per_thresholds.get(str(project_id), threshold))
        rows.append((hours, avg, _join(f"• {project['name']}: {hours:.1f} h", change, sparkline(monthly)), monthly))
        logger.info("%s: %.1fh in %d-%02d (avg %.1fh)", project["name"], hours, year, month, avg)

    total = sum(r[0] for r in rows)
    if total == 0.0:
        logger.info("No entries for %d-%02d — skipping monthly report.", year, month)
        return

    rows.sort(key=lambda r: r[0], reverse=True)
    lines = [r[2] for r in rows]
    totals = [sum(r[3][i] for r in rows) for i in range(_SPARK_MONTHS)]
    lines.append(_join(f"Total: {total:.1f} h", _change(total, sum(r[1] for r in rows), threshold), sparkline(totals)))

    tag_lines = _tag_lines(archive, months[-1], months[-4:-1], threshold)
    if tag_lines:
        lines += ["", "By tag:", *tag_lines]

    month_end = months[-1][1]
    recurring = _recurring_entries(archive, month_end - timedelta(days=1), REPORT_ROUTINES, since=months[0][0])
    if recurring:
        lines += ["", "Recurring:", *_monthly_recurring_lines(recurring, months, threshold)]
    lines += ["", "% vs average of the previous 3 months · bars = last 6 months"]

    _send_alert(apprise_url, f"{calendar.month_name[month]} {year}", lines)


# ---------------------------------------------------------------------------
# The week ahead in past years
# ---------------------------------------------------------------------------

# Most activities a year's section lists, by time; marked ones are listed beyond it.
_TOP_ACTIVITIES = 8


def _past_day(d: date, today: date) -> str:
    """14 Mar, or 14 Mar 2025 outside today's year."""
    return _day_month(d) if d.year == today.year else f"{_day_month(d)} {d.year}"


def _activity_lines(described: list[dict], start: date, end: date, today: date, archive_start: date) -> list[str]:
    """One line per activity tracked on days start..end (end excluded): count and
    total time, most time first, TOGGL_IGNORED_DESCRIPTIONS left out. The top
    _TOP_ACTIVITIES, plus any beyond them with a mark: "since dropped" for a
    routine of that week (recurring as of then) not tracked for the current
    routine's 8 weeks, "first time" when its first entry fell in that week and
    it went on to be tracked in at least 4 distinct weeks, so a one-off isn't
    one (nor anything within 8 weeks of the archive's start, where everything
    would look new)."""
    ignored = load_ignored_descriptions()
    weeks, min_weeks = CURRENT_ROUTINE[0]
    window = timedelta(weeks=weeks)
    first: dict[str, date] = {}
    last: dict[str, date] = {}
    iso_weeks: dict[str, set[tuple[int, int]]] = {}
    week: dict[str, list[dict]] = {}
    for entry in described:
        description, day = entry["description"], entry_day(entry)
        first[description] = min(first.get(description, day), day)
        last[description] = max(last.get(description, day), day)
        iso_weeks.setdefault(description, set()).add(day.isocalendar()[:2])
        if start <= day < end and description not in ignored:
            week.setdefault(description, []).append(entry)
    routines = set(recurring_descriptions(described, end - timedelta(days=1), CURRENT_ROUTINE))

    rows = []
    for description, entries in week.items():
        stats = session_stats(entries)
        mark = ""
        if description in routines and last[description] <= today - window:
            mark = f"since dropped, last {_past_day(last[description], today)}"
        elif (
            first[description] >= start and len(iso_weeks[description]) >= min_weeks and archive_start <= start - window
        ):
            mark = "first time"
        rows.append((stats["total_secs"], description, stats["count"], mark))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [
        " · ".join(p for p in (f"• {description}: {count}× · {format_duration(total)}", mark) if p)
        for rank, (total, description, count, mark) in enumerate(rows)
        if rank < _TOP_ACTIVITIES or mark
    ]


def run_year_ago() -> None:
    """The week ahead (Monday to Sunday) in each past year the archive covers:
    hours per project, archived ones included, against the current weekly
    average, and the activities tracked, marking routines since dropped and
    firsts. Years with nothing tracked are left out. Run on Monday morning."""
    apprise_url = os.environ["APPRISE_URL"]

    archive = _archive()
    today = local_today()

    projects = _projects(archive, apprise_url, include_archived=True)
    earliest = archive.get_earliest_entry_time()
    if not projects or not earliest:
        return

    archive_start = parse_iso(earliest).date()
    week_start = today - timedelta(days=today.weekday())
    project_entries = [(p["name"], archive.get_entries(p["id"])) for p in projects]
    described = archive.get_described_entries(since="")

    # (years back, section lines)
    sections: list[tuple[int, list[str]]] = []
    years = 1
    while (start := _year_ago_monday(week_start, years)) + timedelta(days=7) > archive_start:
        end = start + timedelta(days=7)
        label = _week_label(start, with_year=True)
        lines = []
        for name, hours, entries in _hours_by_project(project_entries, start, end):
            now = _rolling_weekly_avg(entries, today)
            lines.append(f"• {name}: {hours:.1f} h (now {f'{now:.1f} h/wk' if now >= 0.05 else 'none'})")
        logger.info("%s: %d project(s) with hours", label, len(lines))
        activities = _activity_lines(described, start, end, today, archive_start)
        if activities:
            lines += ["Activities:", *activities]
        if lines:
            sections.append((years, [f"{label}:", *lines]))
        years += 1

    if not sections:
        logger.info("Nothing tracked in this week in past years — skipping.")
        return

    title = "This week a year ago" if [y for y, _ in sections] == [1] else "This week in past years"
    lines = sections[0][1]
    for _, section in sections[1:]:
        lines += ["", *section]
    _send_alert(apprise_url, title, lines)


# ---------------------------------------------------------------------------
# Lapsed routines
# ---------------------------------------------------------------------------

# Never call a gap shorter than this a lapse, however frequent the routine.
_MIN_GAP_DAYS = 3


def run_session_gap_alerts() -> None:
    """Nudge when a recurring activity (in its current 8-week routine) has gone
    about twice its usual interval between active days without happening.

    The interval is measured in active *days* (several entries on one day count
    once, e.g. chores). Cooldowns are per description (alert_type
    "session_gap:<description>", project_id 0 = not tied to one project), so
    while a gap lasts it repeats at most every ALERT_COOLDOWN_DAYS — and it
    stops once the routine drops out of the 8-week window.
    """
    apprise_url = os.environ["APPRISE_URL"]
    cooldown_days = int(os.environ.get("ALERT_COOLDOWN_DAYS", "5"))

    archive = _archive()
    _alert_if_stale(archive, apprise_url)
    today = local_today()
    window_weeks = CURRENT_ROUTINE[0][0]
    window_start = today - timedelta(weeks=window_weeks)
    recurring = _recurring_entries(archive, today, CURRENT_ROUTINE, since=window_start)
    if not recurring:
        logger.info("No recurring activities — nothing to check.")
        return

    alert_lines: list[str] = []
    alerted_types: list[str] = []
    lapsed_since: list[date] = []
    for description, entries in recurring.items():
        active_days = {entry_day(e) for e in entries}
        last_date = max(active_days)
        interval = window_weeks * 7 / len(active_days)
        gap_threshold = max(_MIN_GAP_DAYS, round(2 * interval))
        days_since = (today - last_date).days
        if days_since < gap_threshold:
            logger.info("%s: %d days since last time (lapse at %d) — OK", description, days_since, gap_threshold)
            continue
        alert_type = f"session_gap:{description}"
        if archive.is_on_cooldown(alert_type, 0, cooldown_days):
            logger.info("Skipping %s — on cooldown (%dd)", description, cooldown_days)
            continue

        usual = "every day" if round(interval) <= 1 else f"every {round(interval)} days"
        line = f"{description}: {days_since} days since last time ({last_date:%a} {_day_month(last_date)}), usually {usual}"
        logger.info("LAPSED: %s", line)
        alert_lines.append(line)
        alerted_types.append(alert_type)
        lapsed_since.append(last_date)

    if not alert_lines:
        return

    # Nothing tracked at all since the lapses began is more likely a stuck
    # dashboard sync (alerts only read its archive) or a break from tracking
    # than every routine lapsing at once — say that instead of listing them.
    newest_entry = archive.get_last_entry_time()
    if newest_entry:
        newest_date = parse_iso(newest_entry).date()
        if newest_date <= max(lapsed_since):
            alert_lines = [
                f"⚠ Nothing tracked at all since {_day_month(newest_date)} "
                f"({len(alert_lines)} routine{'s' if len(alert_lines) != 1 else ''} overdue)"
                " — is the dashboard sync stuck?"
            ]

    if _send_alert(apprise_url, "Lapsed routines", alert_lines):
        for alert_type in alerted_types:
            archive.mark_alerted(alert_type, [0])


_ENTRYPOINTS = {
    "--digest": run_weekly_digest,
    "--monthly": run_monthly_report,
    "--year-ago": run_year_ago,
    "--session-gap": run_session_gap_alerts,
}


def main() -> None:
    flags = [a for a in sys.argv[1:] if a in _ENTRYPOINTS]
    if len(flags) != 1 or len(sys.argv) != 2:
        sys.exit(f"usage: toggl-alerts {{{'|'.join(_ENTRYPOINTS)}}}")
    if _is_dry_run():
        logger.info("DRY RUN mode enabled — alerts will be logged but not sent")
    _ENTRYPOINTS[flags[0]]()


if __name__ == "__main__":
    main()

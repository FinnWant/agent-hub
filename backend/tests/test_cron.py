"""The cron parser and next-time calculator, daylight saving included."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app import cron
from app.cron import CronError, count_between, describe, label, next_after, parse, upcoming, zone

UTC = timezone.utc
NY = zone("America/New_York")
BERLIN = zone("Europe/Berlin")


def local(tz, *args, fold=0):
    return datetime(*args, tzinfo=tz, fold=fold)


def fires(expr, after, tz, n=1):
    return [t.astimezone(tz) for t in upcoming(parse(expr), after, tz, n)]


def wall(times):
    return [t.strftime("%Y-%m-%d %H:%M %Z") for t in times]


@pytest.mark.parametrize("expr,field,values", [
    ("* * * * *", "minutes", set(range(60))),
    ("*/15 * * * *", "minutes", {0, 15, 30, 45}),
    ("5/20 * * * *", "minutes", {5, 25, 45}),
    ("10-20/5 * * * *", "minutes", {10, 15, 20}),
    ("1,2,30-32 * * * *", "minutes", {1, 2, 30, 31, 32}),
    ("0 9-17 * * *", "hours", set(range(9, 18))),
    ("0 0 1,15 * *", "days", {1, 15}),
    ("0 0 * jan,jul *", "months", {1, 7}),
    ("0 0 * * mon-fri", "weekdays", {1, 2, 3, 4, 5}),
    ("0 0 * * 7", "weekdays", {0}),
    ("0 0 * * 5-7", "weekdays", {5, 6, 0}),
    ("0 0 * * SUN", "weekdays", {0}),
])
def test_fields(expr, field, values):
    assert set(getattr(parse(expr), field)) == values


@pytest.mark.parametrize("expr,needle", [
    ("", "Enter a schedule"),
    ("* * * *", "5 fields"),
    ("* * * * * *", "5 fields"),
    ("60 * * * *", "out of range"),
    ("* 24 * * *", "out of range"),
    ("* * 0 * *", "out of range"),
    ("* * * 13 *", "out of range"),
    ("* * * * 8", "out of range"),
    ("*/0 * * * *", "at least 1"),
    ("20-10 * * * *", "backwards"),
    ("a * * * *", "isn't a valid minute"),
    ("1,,2 * * * *", "isn't a valid minute"),
    ("* * * foo *", "isn't a valid month"),
    ("-1 * * * *", "isn't a valid"),
    ("@reboot", "Unknown shortcut"),
    ("0 0 31 2 *", None),
    ("1" * 200, "too long"),
])
def test_bad_expressions(expr, needle):
    with pytest.raises(CronError) as e:
        c = parse(expr)
        next_after(c, datetime(2026, 1, 1, tzinfo=UTC), UTC)  # 31 February parses, then never fires
    if needle:
        assert needle in str(e.value)
    else:
        assert "never fires" in str(e.value)


def test_macros():
    assert parse("@daily").expr == "0 0 * * *"
    assert parse("@hourly").expr == "0 * * * *"
    assert parse("  @Weekly ").expr == "0 0 * * 0"


def test_next_basic():
    after = datetime(2026, 1, 5, 8, 59, 30, tzinfo=UTC)  # a Monday
    assert next_after(parse("0 9 * * *"), after, UTC) == datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
    # strictly after: from 09:00 exactly, the next is tomorrow
    assert next_after(parse("0 9 * * *"), datetime(2026, 1, 5, 9, 0, tzinfo=UTC), UTC) == \
        datetime(2026, 1, 6, 9, 0, tzinfo=UTC)
    assert wall(fires("*/20 * * * *", after, UTC, 4)) == [
        "2026-01-05 09:00 UTC", "2026-01-05 09:20 UTC", "2026-01-05 09:40 UTC", "2026-01-05 10:00 UTC"]


def test_weekdays_skip_the_weekend():
    friday = datetime(2026, 1, 9, 10, 0, tzinfo=UTC)
    assert wall(fires("0 9 * * 1-5", friday, UTC, 2)) == ["2026-01-12 09:00 UTC", "2026-01-13 09:00 UTC"]


def test_month_ends_and_leap_days():
    assert wall(fires("0 0 31 * *", datetime(2026, 1, 31, 1, tzinfo=UTC), UTC, 2)) == [
        "2026-03-31 00:00 UTC", "2026-05-31 00:00 UTC"]
    assert wall(fires("0 12 29 2 *", datetime(2026, 1, 1, tzinfo=UTC), UTC)) == ["2028-02-29 12:00 UTC"]


def test_day_of_month_or_day_of_week():
    # both restricted: the 13th, or any Friday
    after = datetime(2026, 2, 1, tzinfo=UTC)
    got = wall(fires("0 0 13 * 5", after, UTC, 4))
    assert got == ["2026-02-06 00:00 UTC", "2026-02-13 00:00 UTC", "2026-02-20 00:00 UTC", "2026-02-27 00:00 UTC"]
    got = wall(fires("0 0 1 * 1", datetime(2026, 5, 30, tzinfo=UTC), UTC, 3))
    assert got == ["2026-06-01 00:00 UTC", "2026-06-08 00:00 UTC", "2026-06-15 00:00 UTC"]
    # one side starts with *: both must match (odd days that are Mondays)
    got = wall(fires("0 0 */2 * 1", datetime(2026, 6, 1, 1, tzinfo=UTC), UTC, 2))
    assert got == ["2026-06-15 00:00 UTC", "2026-06-29 00:00 UTC"]


def test_time_zone():
    after = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
    (t,) = fires("0 9 * * *", after, BERLIN)
    assert t.astimezone(UTC) == datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
    (t,) = fires("0 9 * * *", datetime(2026, 7, 1, tzinfo=UTC), BERLIN)
    assert t.astimezone(UTC) == datetime(2026, 7, 1, 7, 0, tzinfo=UTC)


def test_spring_forward_runs_once_at_the_next_valid_time():
    # 8 March 2026: New York goes from 02:00 EST straight to 03:00 EDT; 02:30 doesn't exist.
    before = local(NY, 2026, 3, 7, 12, 0)
    got = wall(fires("30 2 * * *", before, NY, 3))
    assert got == ["2026-03-08 03:00 EDT", "2026-03-09 02:30 EDT", "2026-03-10 02:30 EDT"]


def test_spring_forward_does_not_double_up_with_a_real_time():
    # 02:00, 02:30 (skipped) and 03:00: the skipped ones and 03:00 are one run, not three
    before = local(NY, 2026, 3, 8, 1, 0)
    got = wall(fires("0,30 2,3 * * *", before, NY, 4))
    assert got == ["2026-03-08 03:00 EDT", "2026-03-08 03:30 EDT", "2026-03-09 02:00 EDT", "2026-03-09 02:30 EDT"]


def test_fall_back_runs_once_not_twice():
    # 1 November 2026: New York's 01:00-01:59 happens twice (EDT, then EST).
    before = local(NY, 2026, 10, 31, 12, 0)
    got = wall(fires("30 1 * * *", before, NY, 2))
    assert got == ["2026-11-01 01:30 EDT", "2026-11-02 01:30 EST"]
    # after the first 01:30 the second one (an hour later in real time) isn't another run
    first = fires("30 1 * * *", before, NY)[0]
    assert wall([next_after(parse("30 1 * * *"), first, NY).astimezone(NY)]) == ["2026-11-02 01:30 EST"]
    # looking from inside the repeated hour finds nothing more that night
    inside = local(NY, 2026, 11, 1, 1, 10, fold=1)
    assert wall(fires("30 1 * * *", inside, NY)) == ["2026-11-02 01:30 EST"]


def test_fall_back_hourly_keeps_each_wall_time_once():
    before = local(NY, 2026, 11, 1, 0, 30)
    got = wall(fires("0 * * * *", before, NY, 3))
    assert got == ["2026-11-01 01:00 EDT", "2026-11-01 02:00 EST", "2026-11-01 03:00 EST"]


def test_dst_in_europe():
    # 29 March 2026: Berlin skips 02:00-02:59; 25 October 2026: it has 02:00-02:59 twice
    assert wall(fires("15 2 * * *", local(BERLIN, 2026, 3, 28, 12, 0), BERLIN, 2)) == [
        "2026-03-29 03:00 CEST", "2026-03-30 02:15 CEST"]
    assert wall(fires("15 2 * * *", local(BERLIN, 2026, 10, 24, 12, 0), BERLIN, 2)) == [
        "2026-10-25 02:15 CEST", "2026-10-26 02:15 CET"]


def test_count_between():
    c = parse("0 * * * *")
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert count_between(c, start, datetime(2026, 1, 1, 5, 30, tzinfo=UTC), UTC) == 6
    assert count_between(c, start, datetime(2027, 1, 1, tzinfo=UTC), UTC, cap=50) == 50


@pytest.mark.parametrize("expr,text", [
    ("0 9 * * 1-5", "Weekdays at 9:00"),
    ("0 9 * * *", "Every day at 9:00"),
    ("30 17 * * 1", "Mondays at 17:30"),
    ("0 9 * * 1,3,5", "Mondays, Wednesdays and Fridays at 9:00"),
    ("0 10 * * 0,6", "Weekends at 10:00"),
    ("0 0 1 * *", "On the 1st of the month at 0:00"),
    ("0 6 1,15 * *", "On the 1st and 15th of the month at 6:00"),
    ("0 9,17 * * *", "Every day at 9:00 and 17:00"),
    ("*/15 * * * *", "Every 15 minutes"),
    ("*/15 9-17 * * 1-5", "Every 15 minutes from 9:00 to 17:45 on weekdays"),
    ("* * * * *", "Every minute"),
    ("0 * * * *", "Every hour"),
    ("5 * * * *", "Every hour at 5 minutes past"),
    ("0 */6 * * *", "Every 6 hours"),
    ("0 0 1 1 *", "On the 1st of the month in January at 0:00"),
    ("0 0 13 * 5", "On the 13th of the month and on Fridays at 0:00"),
    ("0 8 * 6-8 1-5", "Weekdays in June, July and August at 8:00"),
])
def test_describe(expr, text):
    assert describe(parse(expr)) == text


def test_label():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert label(datetime(2026, 1, 5, 9, 0, tzinfo=UTC), UTC, now) == "Mon 5 Jan 09:00"
    assert label(datetime(2027, 1, 4, 8, 0, tzinfo=UTC), BERLIN, now) == "Mon 4 Jan 2027 09:00"


def test_zones():
    with pytest.raises(CronError):
        zone("Mars/Olympus")
    with pytest.raises(CronError):
        zone("../../etc/passwd")
    assert "Europe/Berlin" in cron.zones()
    zone(cron.local_zone())

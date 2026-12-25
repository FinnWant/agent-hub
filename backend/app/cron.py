"""Five-field cron expressions: parsing, when one next fires in a time zone, and a plain description.

Times are wall-clock times in the schedule's zone, each matched at most once a day:
- A time that doesn't exist (skipped when clocks go forward) fires once, at the first minute
  that does exist after it.
- A time that happens twice (when clocks go back) fires once, the first time.
Day of month and day of week combine as in Vixie cron: when both are restricted (neither starts
with `*`), a day matching either one counts; otherwise both must match.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

MAX_LEN = 120
SEARCH_DAYS = 366 * 8 + 2  # long enough for any 29 February
MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                      "nov", "dec"), start=1)}
DAYS = {d: i for i, d in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}
MACROS = {"@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *", "@weekly": "0 0 * * 0",
          "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *"}
FIELD_NAMES = ("minute", "hour", "day of month", "month", "day of week")
BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_PART = re.compile(r"^(?:(\*)|([a-z0-9]+)(?:-([a-z0-9]+))?)(?:/(\d{1,3}))?$")


class CronError(ValueError):
    """An expression or time zone that can't be used, in words for the owner."""


@dataclass(frozen=True)
class Cron:
    expr: str
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 is Sunday
    dom_star: bool
    dow_star: bool
    fields: tuple[str, ...]

    def day_matches(self, d: date) -> bool:
        if d.month not in self.months:
            return False
        dom = d.day in self.days
        dow = d.isoweekday() % 7 in self.weekdays
        if self.dom_star or self.dow_star:
            return dom and dow
        return dom or dow


def _value(token: str, index: int) -> int:
    names = MONTHS if index == 3 else DAYS if index == 4 else {}
    if token in names:
        return names[token]
    if not token.isdigit():
        raise CronError(f"{token!r} isn't a valid {FIELD_NAMES[index]}")
    return int(token)


def _field(text: str, index: int) -> tuple[frozenset[int], bool]:
    lo, hi = BOUNDS[index]
    values: set[int] = set()
    for part in text.split(","):
        m = _PART.match(part)
        if not m:
            raise CronError(f"{part!r} isn't a valid {FIELD_NAMES[index]}")
        star, a, b, step = m.groups()
        if star:
            start, end = lo, hi
        else:
            start = _value(a, index)
            # "5/15" means from 5 to the end, every 15
            end = _value(b, index) if b else (hi if step else start)
        n = int(step) if step else 1
        if n < 1:
            raise CronError(f"The step in {part!r} must be at least 1")
        for v in (start, end):
            if not lo <= v <= hi:
                raise CronError(f"{v} is out of range for the {FIELD_NAMES[index]} ({lo}-{hi if index != 4 else 6})")
        if start > end:
            raise CronError(f"The range {part!r} runs backwards")
        values.update(range(start, end + 1, n))
    if index == 4 and 7 in values:  # 7 is Sunday too
        values.discard(7)
        values.add(0)
    return frozenset(values), text.startswith("*")


def parse(expr: str) -> Cron:
    """A five-field expression (minute hour day-of-month month day-of-week), or a macro such as @daily."""
    text = " ".join((expr or "").lower().split())
    if not text:
        raise CronError("Enter a schedule, for example 0 9 * * 1-5")
    if len(text) > MAX_LEN:
        raise CronError("That expression is too long")
    text = MACROS.get(text, text)
    if text.startswith("@"):
        raise CronError(f"Unknown shortcut {text!r}: use @hourly, @daily, @weekly, @monthly or @yearly")
    fields = text.split(" ")
    if len(fields) != 5:
        raise CronError(f"A schedule has 5 fields (minute hour day month weekday); this one has {len(fields)}")
    parsed = [_field(f, i) for i, f in enumerate(fields)]
    return Cron(expr=" ".join(fields), minutes=tuple(sorted(parsed[0][0])), hours=tuple(sorted(parsed[1][0])),
                days=parsed[2][0], months=parsed[3][0], weekdays=parsed[4][0], dom_star=parsed[2][1],
                dow_star=parsed[4][1], fields=tuple(fields))


def zone(name: str) -> ZoneInfo:
    if not name or len(name) > 64 or name.startswith("/") or ".." in name:
        raise CronError("Choose a time zone such as Europe/Berlin")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise CronError(f"Unknown time zone {name!r}") from None


def zones() -> list[str]:
    return sorted(z for z in available_timezones() if "/" in z or z == "UTC")


def local_zone() -> str:
    """The server's own zone as an IANA name (UTC if it can't be told)."""
    import os

    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        candidates.append(Path("/etc/timezone").read_text().strip())
    except OSError:
        pass
    try:
        target = str(Path("/etc/localtime").resolve())
        if "zoneinfo/" in target:
            candidates.append(target.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    for name in candidates:
        try:
            if name:
                zone(name)
                return name
        except CronError:
            continue
    return "UTC"


def _resolve(naive: datetime, tz: ZoneInfo) -> datetime:
    """The instant (UTC) a wall-clock time stands for: its first occurrence, or, if the clocks
    skipped it, the first minute after it that exists."""
    for _ in range(26 * 60):
        aware = naive.replace(tzinfo=tz, fold=0)
        utc = aware.astimezone(timezone.utc)
        if utc.astimezone(tz).replace(tzinfo=None) == naive:
            return utc
        naive += timedelta(minutes=1)
    raise CronError("That time doesn't exist in this time zone")


def next_after(cron: Cron, after: datetime, tz: ZoneInfo) -> datetime:
    """The first time strictly after `after` (aware) that the schedule fires, as an aware UTC datetime.
    Wall-clock times are walked forward from `after`'s own, so a repeated hour isn't walked twice."""
    after_utc = after.astimezone(timezone.utc)
    start = after_utc.astimezone(tz).replace(tzinfo=None, second=0, microsecond=0) + timedelta(minutes=1)
    day = start.date()
    for _ in range(SEARCH_DAYS):
        if cron.day_matches(day):
            for h in cron.hours:
                if day == start.date() and h < start.hour:
                    continue
                for m in cron.minutes:
                    if day == start.date() and h == start.hour and m < start.minute:
                        continue
                    at = _resolve(datetime.combine(day, time(h, m)), tz)
                    if at > after_utc:
                        return at
        day += timedelta(days=1)
    raise CronError("This schedule never fires (check the day and month)")


def upcoming(cron: Cron, after: datetime, tz: ZoneInfo, n: int) -> list[datetime]:
    out: list[datetime] = []
    for _ in range(n):
        after = next_after(cron, after, tz)
        out.append(after)
    return out


def count_between(cron: Cron, start: datetime, end: datetime, tz: ZoneInfo, cap: int = 1000) -> int:
    """How many times it fires in [start, end] (at most `cap`)."""
    n = 0
    at = start - timedelta(seconds=1)
    while n < cap:
        try:
            at = next_after(cron, at, tz)
        except CronError:
            break
        if at > end:
            break
        n += 1
    return n


def label(at: datetime, tz: ZoneInfo, now: datetime | None = None) -> str:
    """'Mon 6 Jan 09:00' in the zone; 'Mon 4 Jan 2027 09:00' when it isn't this year."""
    local = at.astimezone(tz)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    year = "" if local.year == now.year else f" {local.year}"
    return f"{local:%a} {local.day} {local:%b}{year} {local:%H:%M}"


_DAY_NAMES = ("Sundays", "Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays")
_MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
                "October", "November", "December")


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _hm(h: int, m: int) -> str:
    return f"{h}:{m:02d}"


def _runs(values: tuple[int, ...]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for v in values:
        if out and v == out[-1][1] + 1:
            out[-1] = (out[-1][0], v)
        else:
            out.append((v, v))
    return out


def _step(field: str) -> int | None:
    m = re.fullmatch(r"\*/(\d+)", field)
    return int(m.group(1)) if m else None


def _days(c: Cron) -> tuple[str, str]:
    """(as a sentence's start, as its end) for the days it runs on."""
    dows = sorted(c.weekdays)
    dow_text = ("weekdays" if dows == [1, 2, 3, 4, 5] else "weekends" if dows == [0, 6]
                else _join([_DAY_NAMES[d] for d in dows]))
    days = sorted(c.days)
    if len(days) <= 3:
        dom_text = f"the {_join([_ordinal(d) for d in days])} of the month"
    else:
        dom_text = "days " + ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in _runs(tuple(days))) + " of the month"
    if c.dom_star and c.dow_star:
        if len(dows) == 7 and len(days) == 31:
            start, end = "Every day", ""
        elif len(days) == 31:
            start, end = dow_text[0].upper() + dow_text[1:], f"on {dow_text}"
        elif len(dows) == 7:
            step = _step(c.fields[2])
            text = f"every {_ordinal(step)} day of the month" if step else f"on {dom_text}"
            start, end = text[0].upper() + text[1:], text
        else:
            start = end = f"on {dom_text} if it's a {dow_text.rstrip('s')}"
    elif c.dom_star:
        start, end = (dow_text[0].upper() + dow_text[1:], f"on {dow_text}") if len(days) == 31 else \
            (f"On {dom_text} if it's one of the {dow_text}", f"on {dom_text} if it's one of the {dow_text}")
    elif c.dow_star:
        start, end = f"On {dom_text}", f"on {dom_text}"
    else:
        start, end = f"On {dom_text} and on {dow_text}", f"on {dom_text} and on {dow_text}"
    if len(c.months) < 12:
        months = " in " + _join([_MONTH_NAMES[m - 1] for m in sorted(c.months)])
        start, end = start + months, (end + months if end else months.strip())
    return start, end


def describe(c: Cron) -> str:
    """In plain words: 'Weekdays at 9:00', 'Every 15 minutes on weekdays'."""
    start, end = _days(c)
    all_minutes, all_hours = len(c.minutes) == 60, len(c.hours) == 24
    m_step, h_step = _step(c.fields[0]), _step(c.fields[1])
    periodic = None
    if all_minutes:
        periodic = "every minute"
    elif m_step:
        periodic = f"every {m_step} minutes"
    elif all_hours and len(c.minutes) == 1:
        periodic = "every hour" + (f" at {c.minutes[0]} minutes past" if c.minutes[0] else "")
    elif h_step and len(c.minutes) == 1:
        periodic = f"every {h_step} hours" + (f" at {c.minutes[0]} minutes past" if c.minutes[0] else "")
    if periodic and (all_minutes or m_step) and not all_hours:
        runs = _runs(c.hours)
        if len(runs) == 1:
            a, b = runs[0]
            periodic += f" from {_hm(a, 0)} to {_hm(b, c.minutes[-1])}"
        else:
            periodic += f" during hours {', '.join(f'{a}-{b}' if a != b else str(a) for a, b in runs)}"
    if periodic:
        text = periodic + (f" {end}" if end else "")
        return text[0].upper() + text[1:]
    times = [_hm(h, m) for h in c.hours for m in c.minutes]
    when = (f"at {_join(times)}" if len(times) <= 6
            else f"at minute {','.join(map(str, c.minutes))} of hours {','.join(map(str, c.hours))}")
    return f"{start} {when}"

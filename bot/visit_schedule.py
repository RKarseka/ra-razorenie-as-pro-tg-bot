"""Calendar rules for visits, shared by schedule creation and execution."""

from datetime import date, datetime, timedelta, timezone

MINSK = timezone(timedelta(hours=3))
EVERY_DAY = 0b1111111
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def local_day(timestamp: float) -> date:
    return datetime.fromtimestamp(timestamp, MINSK).date()


def first_matching_day(start: date, weekdays: int, end: date | None) -> date | None:
    for offset in range(7):
        if offset > (date.max - start).days:
            break
        day = start + timedelta(days=offset)
        if end is not None and day > end:
            break
        if weekdays & (1 << day.weekday()):
            return day
    return None


def first_overlap(due, weekdays, end, other) -> date | None:
    start = local_day(due)
    other_start = local_day(other["due"])
    other_end = date.fromisoformat(other["until_day"]) if other["until_day"] else None
    if not weekdays:
        weekdays, end = 1 << start.weekday(), start
    other_weekdays = other["weekdays"]
    if not other_weekdays:
        other_weekdays, other_end = 1 << other_start.weekday(), other_start
    bounds = [day for day in (end, other_end) if day is not None]
    return first_matching_day(max(start, other_start), weekdays & other_weekdays,
                              min(bounds) if bounds else None)

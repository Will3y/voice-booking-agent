"""Slot computation: which appointments fit between the busy periods of a calendar.

Pure functions over plain values. The calendar client (Google or in-memory)
only has to provide the list of busy intervals.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.rules import BusinessRules, Period, SlotRejection

# When several offers fall in the same half-day, keep them at least this far
# apart so the caller gets real alternatives rather than 9:00, 9:30, 10:00.
MIN_OFFER_SPACING = timedelta(minutes=90)


@dataclass(frozen=True, slots=True)
class Interval:
    """A half-open time range [start, end), with timezone-aware bounds.

    A dataclass rather than a Pydantic model: this is an internal value that is
    never parsed from JSON, so it needs no validation machinery. `frozen=True`
    makes it immutable and hashable; `slots=True` drops the per-instance dict.
    """

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("Interval bounds must be timezone-aware")
        if self.end <= self.start:
            raise ValueError("Interval must end after it starts")

    def overlaps(self, other: "Interval", margin: timedelta = timedelta(0)) -> bool:
        """True if the two ranges are closer than `margin` to each other."""
        return self.start < other.end + margin and other.start < self.end + margin


def is_free(candidate: Interval, busy: Sequence[Interval], buffer: timedelta) -> bool:
    return not any(candidate.overlaps(period, buffer) for period in busy)


def validate_slot(
    rules: BusinessRules,
    start: datetime,
    duration: timedelta,
    busy: Sequence[Interval],
    now: datetime,
) -> SlotRejection | None:
    """Full check done right before writing to the calendar: rules, then conflicts."""
    rejection = rules.check_slot(start, duration, now)
    if rejection is not None:
        return rejection
    if not is_free(Interval(start, start + duration), busy, rules.travel_buffer):
        return SlotRejection.CONFLICT
    return None


def find_slots(
    rules: BusinessRules,
    duration: timedelta,
    busy: Sequence[Interval],
    now: datetime,
    *,
    preferred_day: date | None = None,
    earliest_day: date | None = None,
    period: Period | None = None,
) -> list[Interval]:
    """Return up to `rules.max_slots` free slots, in chronological order.

    `preferred_day` restricts the search to that day; `earliest_day` only moves
    its starting point; `period` keeps mornings or afternoons.
    """
    first_day = rules.earliest_start(now).date()
    last_day = rules.last_bookable_day(now)
    if earliest_day is not None:
        first_day = max(first_day, earliest_day)
    if preferred_day is not None:
        first_day = max(first_day, preferred_day)
        last_day = min(last_day, preferred_day)

    free = [
        candidate
        for candidate in _candidates(rules, duration, now, first_day, last_day)
        if (period is None or rules.period_of(candidate.start) == period)
        and is_free(candidate, busy, rules.travel_buffer)
    ]
    return _pick_offers(rules, free)


def _candidates(
    rules: BusinessRules, duration: timedelta, now: datetime, first_day: date, last_day: date
) -> Iterator[Interval]:
    """Every start on the grid that respects opening hours and the minimum notice.

    A generator (`yield`): values are produced one at a time, like a JS
    `function*`, so the caller filters them without building a full list first.
    """
    earliest = rules.earliest_start(now)
    day = first_day
    while day <= last_day:
        if rules.is_working_day(day):
            start, closing = rules.working_hours(day)
            while start + duration <= closing:
                if start >= earliest:
                    yield Interval(start, start + duration)
                start += rules.slot_step
        day += timedelta(days=1)


def _pick_offers(rules: BusinessRules, free: Sequence[Interval]) -> list[Interval]:
    """Choose which free slots to offer: varied first, then as early as possible.

    Pass 1 takes the first slot of each half-day (Tuesday morning, Tuesday
    afternoon, Wednesday morning...). Pass 2 only runs when that is not enough,
    typically when the caller asked for one specific half-day.
    """
    picked: list[Interval] = []
    seen_half_days: set[tuple[date, Period]] = set()
    for slot in free:
        half_day = (slot.start.date(), rules.period_of(slot.start))
        if half_day not in seen_half_days:
            seen_half_days.add(half_day)
            picked.append(slot)
            if len(picked) == rules.max_slots:
                return picked

    for slot in free:
        if all(abs(slot.start - other.start) >= MIN_OFFER_SPACING for other in picked):
            picked.append(slot)
            if len(picked) == rules.max_slots:
                break
    return sorted(picked, key=lambda slot: slot.start)
